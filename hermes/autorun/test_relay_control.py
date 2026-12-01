"""Exercise the production turn controller with a local gateway and judge double."""
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import json
import sqlite3
import time
from contextlib import closing
from types import SimpleNamespace
import autorun as c


class Robot(c.Live):
    def __init__(self, root, verdict=True, tag=c.READY):
        self.root=root; self.log=[]; self.n=0; self.last={}; self.verdict=verdict; self.tag=tag
        self.file=root/'fixture.db';self.args=SimpleNamespace(model='test-model');self.deadline=float('inf')
        if not self.file.exists():
            with self.db() as db, db:
                db.executescript('CREATE TABLE sessions(id,cwd,model,parent_session_id,end_reason,started_at,ended_at,created_source);CREATE TABLE messages(id INTEGER PRIMARY KEY,session_id,role,content,tool_calls,active DEFAULT 1);')
                db.execute('INSERT INTO sessions(id,cwd,model) VALUES(?,?,?)',('A',str(root),'test-model'));self.add(db,'A','assistant','initial task approved')
    def db(self): return closing(sqlite3.connect(self.file))
    def add(self,db,sid,role,text): return db.execute('INSERT INTO messages(session_id,role,content) VALUES(?,?,?)',(sid,role,text)).lastrowid
    def usage(self,sid):
        self.n+=1; self.log.append(('usage',sid));return c.context_decision(dict(context_used=200000 if self.n==5 else 199999,context_max=1050000))
    def connect(self,**kw):
        self.attached=None; return self
    async def __aenter__(self):return self
    async def __aexit__(self,*exc):pass
    async def rpc(self,method,session_id,**params):
        sid=session_id
        if method=='session.resume':
            assert params == {'omit_messages': True}
            self.attached=sid
            return dict(session_id=sid, stored_session_id=sid, subscription_id='mock-sub', running=False)
        assert method=='prompt.submit'
        if self.attached!=sid: raise ValueError('permission_denied')
        text=params['text']
        with self.db() as db,db:
            self.add(db,sid,'user',text); self.log.append(('prepare' if text.startswith(c.PREP) else 'work',sid))
            if text.startswith(c.PREP):
                (self.root/'STATUS.md').write_text('Measured stars A and B.',encoding='utf-8');p=self.root/'relay_baton.md';s=p.read_text(encoding='utf-8');p.write_text(s.replace('待測','已測 A 和 B；下一步測 C'),encoding='utf-8');os.utime(self.root/'STATUS.md',ns=(2000000000,2000000000));os.utime(p,ns=(3000000000,3000000000));out=self.tag
            elif sid=='B' and getattr(self,'pending_check',False) and not text.startswith(c.VERIFY_WORK): out=c.VERIFY
            elif sid=='B': (self.root/'completed.txt').write_text('C measured');out=c.DONE
            else: out=c.MORE
            self.add(db,sid,'assistant',out)
    def launch(self,sid):
        with self.db() as db,db:
            self.log.append(('launch',sid));db.execute('INSERT INTO sessions(id,cwd,model) VALUES(?,?,?)',('B',str(self.root),'test-model'));anchor=self.add(db,'B','user','handoff');self.add(db,'B','assistant','Goal: measure stars; A and B are done. Next: C.')
        return 'B',anchor
    def review(self,packet,alignment):
        assert '下一步測 C' in packet['note'] and 'Next: C' in alignment;self.log.append(('review','B'));return self.verdict

class Tests(unittest.TestCase):
    def setUp(self):
        t=TemporaryDirectory(dir=os.environ.get('TMPDIR'));self.addCleanup(t.cleanup);self.p=Path(t.name).resolve()
        (self.p/'AGENT.md').write_text(f'CWD: {self.p}\n只測三顆星',encoding='utf-8');(self.p/'STATUS.md').write_text('ready')
        (self.p/'relay_baton.md').write_text('最終目標：測三顆星\n換手條件：缺資料即停\n現在在哪：待測\n啟動授權：YES\n',encoding='utf-8')

    def run_robot(self,io):
        with patch.object(c,'_import_gateway_client',return_value=(io.connect,None,None)),patch.object(c,'_context_gateway_endpoint',return_value='offline'):
            return c.drive(io,'A',12,1)
    def test_one_grant_fifth_turn_handoff_review_and_completion(self):
        io=Robot(self.p);self.assertEqual(self.run_robot(io),'B');self.assertEqual((self.p/'completed.txt').read_text(),'C measured');self.assertEqual(io.log,[('usage','A'),('work','A')]*4+[('usage','A'),('prepare','A'),('launch','A'),('review','B'),('usage','B'),('work','B')]);print('offline trace:',io.log)

    def test_checkpoint_continues_same_session_without_new_grant(self):
        io = Robot(self.p)
        replies = ['文件已同步；還有已核准工作。\n' + c.MORE, c.DONE]
        with patch.object(io, 'turn', side_effect=replies) as send, patch.object(io, 'launch') as launch:
            self.assertEqual(c.drive(io, 'A', 2, 0), 'A')
        self.assertEqual([call.args for call in send.call_args_list], [('A', c.WORK)] * 2)
        self.assertIn('就在本回合繼續執行', c.WORK)
        launch.assert_not_called()
    def test_destination_uses_default_model_and_is_not_model_checked(self):
        io=Robot(self.p); io.args.source_session='A'; io.args.source_model='test-model'; io.args.model='other'
        io.identity('A'); io.launch('A')
        io.identity('B')

    def test_B_pending_acceptance_runs_in_same_session_after_review(self):
        io=Robot(self.p); io.pending_check=True
        self.assertEqual(self.run_robot(io),'B')
        with io.db() as db:
            rows=db.execute("SELECT content FROM messages WHERE session_id='B' AND role='user' ORDER BY id").fetchall()
        self.assertEqual([r[0].split('\nrelay-input: ')[0] for r in rows],['handoff',c.WORK,c.VERIFY_WORK])
        self.assertEqual(io.log.count(('review','B')),1)
        self.assertEqual((self.p/'completed.txt').read_text(),'C measured')

    def test_pending_acceptance_cannot_extend_budget(self):
        io=Robot(self.p)
        with patch.object(io,'turn',return_value=c.VERIFY) as turn:
            with self.assertRaisesRegex(c.Hold,'回合上限'): c.drive(io,'A',1,1)
            turn.assert_called_once_with('A',c.WORK)

    def test_reject_no_release(self):
        io=Robot(self.p,verdict=False)
        with self.assertRaises(c.Hold):self.run_robot(io)
        self.assertEqual(io.log[-1],('review','B'));self.assertFalse((self.p/'completed.txt').exists())

    def check_turn_boundary(self, fault, expected):
        io=Robot(self.p); calls=[]; original=io.rpc
        async def gated(method, **params):
            calls.append(method)
            if method==fault: raise ValueError('permission_denied')
            result=await original(method, **params)
            if method=='session.resume':
                if fault=='new_input':
                    with io.db() as db, db: io.add(db,'A','user','Stop')
                if isinstance(fault,dict): result.update(fault)
            return result
        with patch.object(io,'rpc',gated),patch.object(c,'_import_gateway_client',return_value=(io.connect,None,None)),patch.object(c,'_context_gateway_endpoint',return_value='offline'):
            with self.assertRaisesRegex(c.Hold,expected): io.turn('A',c.WORK)
        self.assertEqual(calls,['session.resume']+(['prompt.submit'] if fault=='prompt.submit' else []))
        self.assertNotIn(('work','A'),io.log)

    def test_resume_denied_no_submit(self): self.check_turn_boundary('session.resume','session.resume: permission_denied')
    def test_no_subscription_no_submit(self): self.check_turn_boundary({'subscription_id':''},'訂閱')
    def test_wrong_destination_no_submit(self): self.check_turn_boundary({'stored_session_id':'B'},'對話')
    def test_resume_running_snapshot_does_not_block_single_submit(self):
        io=Robot(self.p); calls=[]; original=io.rpc
        async def rpc(method, **params):
            calls.append(method)
            result=await original(method, **params)
            if method=='session.resume': result['running']=True
            return result
        with patch.object(io,'rpc',rpc),patch.object(c,'_import_gateway_client',return_value=(io.connect,None,None)),patch.object(c,'_context_gateway_endpoint',return_value='offline'):
            self.assertEqual(io.turn('A',c.WORK),c.MORE)
        self.assertEqual(calls,['session.resume','prompt.submit'])
    def test_intervening_input_no_submit(self): self.check_turn_boundary('new_input','新輸入')
    def test_submit_denied_no_retry(self): self.check_turn_boundary('prompt.submit','prompt.submit: permission_denied')
    def test_done_at_threshold_no_launch(self):
        io=Robot(self.p,tag=c.DONE);self.assertEqual(self.run_robot(io),'A');self.assertNotIn(('launch','A'),io.log)
    def test_stop_before_model_or_gateway(self):
        io=Robot(self.p);p=self.p/'relay_baton.md';p.write_text('#停止以下自動流程。\n'+p.read_text(encoding='utf-8'),encoding='utf-8')
        with self.assertRaises(c.Hold):self.run_robot(io)
        self.assertFalse(io.log)
    def test_observer_limits_and_handoff(self):
        from unittest.mock import Mock
        mark=(0,None); no=lambda *args,**kw:None
        for case in ('missing','compression','deadline','threshold'):
            with self.subTest(case=case):
                io=Mock(deadline=1e12); io.compression_mark.return_value=mark
                if case=='missing': io.usage.side_effect=c.Fail('unknown',2)
                if case=='compression': io.compression_mark.side_effect=[mark,(1,12),(1,12)]
                if case=='deadline': io.guard.side_effect=c.Hold('deadline')
                if case in ('threshold','compression'):
                    io.usage.side_effect=[c.context_decision(dict(context_used=n,context_max=1050000)) for n in (199999,200000)]
                    self.assertEqual(c.observe_first(io,'A',no,no),(1,12) if case=='compression' else mark)
                else:
                    with self.assertRaises(c.Hold):c.observe_first(io,'A',no,no)
                    self.assertEqual(io.usage.call_count,3 if case=='missing' else 0)
                io.turn.assert_not_called(); io.launch.assert_not_called()

    def test_observed_threshold_is_not_lost_on_second_read(self):
        io=Robot(self.p,tag=c.DONE);io.compression_mark=lambda sid:(0,None)
        with patch.object(c,'_import_gateway_client',return_value=(io.connect,None,None)),patch.object(c,'_context_gateway_endpoint',return_value='offline'):
            self.assertEqual(c.drive(io,'A',3,1,observed=(0,None)),'A')
        self.assertEqual(io.log,[('prepare','A')])

    def test_bad_judgment(self):
        good=dict(route='openrouter/decisions',answers={'goal':dict(type='noul',noul=.97)});self.assertTrue(c.passed(good,['goal'],.95))
        for bad in [None,{},good|{'truncated':True},good|{'cost_usd':.01},good|{'answers':{}},good|{'answers':{'goal':{'type':'noul','noul':True}}}]:self.assertFalse(c.passed(bad,['goal'],.95))

    def supervised(self, io, turns=8, hops=1, journal_name='relay.jsonl'):
        io.sid = getattr(io, 'sid', 'A')
        io.args.turns = turns
        io.args.handoffs = hops
        events = []
        sup = io.supervisor = c.RelaySupervisor(io, self.p / journal_name, lambda e, **d: events.append((e, d)))
        return sup, events

    def run_supervised(self, io, sup, **kw):
        with patch.object(c, '_import_gateway_client', return_value=(io.connect, None, None)), \
             patch.object(c, '_context_gateway_endpoint', return_value='offline'):
            return c.drive(io, io.sid, sup.turns, sup.hops, supervisor=sup, record=sup.record, **kw)

    def test_milestone_and_done_exit_cleanly_without_hostage_parking(self):
        for marker in (c.DONE, c.MILESTONE):
            with self.subTest(marker=marker):
                io = Robot(self.p)
                sup, events = self.supervised(io, turns=4, hops=0, journal_name=f'{marker}.jsonl')
                with patch.object(io, 'turn', return_value=f'本段完成\n{marker}'):
                    self.assertEqual(c.drive(io, 'A', sup.turns, sup.hops, supervisor=sup, record=sup.record), 'A')
                done_events = [d for e, d in events if e == 'segment_completed']
                self.assertEqual(len(done_events), 1)
                self.assertEqual(done_events[0]['marker'], marker)

    def test_worker_block_records_blocked_and_exits_immediately(self):
        io = Robot(self.p)
        sup, events = self.supervised(io)
        with patch.object(io, 'turn', return_value='需要裁決方案 A 或 B\n' + c.BLOCK):
            with self.assertRaisesRegex(c.Hold, '需裁決或阻塞'):
                c.drive(io, 'A', sup.turns, sup.hops, supervisor=sup, record=sup.record)
        saved = json.loads(sup.state_path.read_text(encoding='utf-8'))
        self.assertEqual((saved['state'], saved['stage']), ('blocked', 'worker_blocked'))
        self.assertIn('方案 A 或 B', saved['reason'])

    def test_expired_grant_and_stop_file_exit_cleanly(self):
        io = Robot(self.p); io.deadline = time.monotonic() - 1
        sup, _ = self.supervised(io)
        with self.assertRaisesRegex(c.Hold, '授權時間已到'):
            self.run_supervised(io, sup)
        saved = json.loads(sup.state_path.read_text(encoding='utf-8'))
        self.assertEqual((saved['state'], saved['stage']), ('blocked', 'initial_grant'))

        io2 = Robot(self.p)
        sup2, _ = self.supervised(io2, journal_name='stop.jsonl')
        sup2.stop_path.write_text('stop\n', encoding='utf-8')
        with self.assertRaises(c.RelayStop):
            self.run_supervised(io2, sup2)

    def test_uncertain_submit_reconciles_across_restart_without_replay(self):
        io = Robot(self.p); submits = 0
        sup, events = self.supervised(io)
        rpc = io.rpc

        async def dispatch(method, session_id, **params):
            nonlocal submits
            result = await rpc(method, session_id, **params)
            if method == 'prompt.submit':
                submits += 1
                if submits == 1:
                    raise TimeoutError('receipt lost after write')
            return result

        with patch.object(c, '_import_gateway_client', return_value=(io.connect, None, None)), \
             patch.object(c, '_context_gateway_endpoint', return_value='offline'), \
             patch.object(io, 'rpc', dispatch):
            with self.assertRaisesRegex(c.Hold, 'prompt.submit: TimeoutError'):
                sup.step('work_turn', lambda: io.turn('A', c.WORK))
            # 狀態檔為 blocked，重啟前將 state 模擬為中斷中的 dispatching 以驗證送達對帳不重送
            saved = json.loads(sup.state_path.read_text(encoding='utf-8'))
            saved['state'] = 'dispatching'
            sup.state_path.write_text(json.dumps(saved, ensure_ascii=False), encoding='utf-8')
            io2 = Robot(self.p); io2.file = io.file; io2.sid = 'A'
            sup2, _ = self.supervised(io2)
            sup2.restore(c.load_carried(sup.state_path, 'A'))
            self.assertEqual(sup2.step('work_turn', lambda: io2.turn('A', c.WORK)), c.MORE)
        self.assertEqual(submits, 1)

    def test_single_controller_manages_two_hops_without_child_controller(self):
        class MultiHopRobot(Robot):
            def __init__(self, root):
                super().__init__(root)
                self.hop_idx = 0

            def usage(self, sid):
                self.n += 1
                self.log.append(('usage', sid))
                hit = (sid == 'A' and self.n == 2) or (sid == 'B1' and self.n == 4)
                return c.context_decision(dict(context_used=200000 if hit else 50000, context_max=1050000))

            def launch(self, sid=None):
                self.hop_idx += 1
                dest = f'B{self.hop_idx}'
                with self.db() as db, db:
                    self.log.append(('launch', sid, dest))
                    db.execute('INSERT INTO sessions(id,cwd,model) VALUES(?,?,?)', (dest, str(self.root), 'worker-default'))
                    anchor = self.add(db, dest, 'user', 'handoff')
                    self.add(db, dest, 'assistant', 'Next: C')
                return dest, anchor

            async def rpc(self, method, session_id, **params):
                if method == 'session.resume':
                    self.attached = session_id
                    return dict(session_id=session_id, stored_session_id=session_id, subscription_id='sub', running=False)
                text = params['text']
                with self.db() as db, db:
                    self.add(db, session_id, 'user', text)
                    self.log.append(('prepare' if text.startswith(c.PREP) else 'work', session_id))
                    if text.startswith(c.PREP):
                        t_ns = time.time_ns() + self.hop_idx * 10_000_000
                        (self.root / 'STATUS.md').write_text(f'hop {self.hop_idx}', encoding='utf-8')
                        p = self.root / 'relay_baton.md'
                        s = p.read_text(encoding='utf-8')
                        if '下一步測 C' not in s:
                            s = s.replace('待測', '下一步測 C')
                        p.write_text(s + f'\n<!-- hop {self.hop_idx} -->\n', encoding='utf-8')
                        os.utime(self.root / 'STATUS.md', ns=(t_ns, t_ns))
                        os.utime(p, ns=(t_ns + 1000, t_ns + 1000))
                        out = c.READY
                    elif session_id == 'B2':
                        out = c.MILESTONE
                    else:
                        out = c.MORE
                    self.add(db, session_id, 'assistant', out)

        io = MultiHopRobot(self.p)
        sup, events = self.supervised(io, turns=10, hops=2)
        self.assertEqual(self.run_supervised(io, sup), 'B2')
        self.assertEqual([x for x in io.log if x[0] == 'launch'], [('launch', 'A', 'B1'), ('launch', 'B1', 'B2')])
        self.assertEqual(sup.hops, 0)

    def test_kickoff_launches_first_worker_without_touching_design_session(self):
        class KickoffRobot(Robot):
            def launch(self, sid=None):
                with self.db() as db, db:
                    self.log.append(('launch', sid))
                    db.execute('INSERT INTO sessions(id,cwd,model) VALUES(?,?,?)', ('W1', str(self.root), 'hydrogen-default'))
                    anchor = self.add(db, 'W1', 'user', 'kickoff')
                    self.add(db, 'W1', 'assistant', 'Next: C')
                return 'W1', anchor

            def review(self, packet, alignment):
                self.log.append(('review', 'W1'))
                return True

            async def rpc(self, method, session_id, **params):
                if method == 'session.resume':
                    self.attached = session_id
                    return dict(session_id=session_id, stored_session_id=session_id, subscription_id='sub', running=False)
                with self.db() as db, db:
                    self.add(db, session_id, 'user', params['text'])
                    self.log.append(('work', session_id))
                    self.add(db, session_id, 'assistant', c.DONE)

        io = KickoffRobot(self.p)
        io.sid = 'DESIGN_HIGH_TIER'
        sup, events = self.supervised(io, turns=4, hops=0)
        self.assertEqual(self.run_supervised(io, sup, kickoff=True), 'W1')
        # 設計對話 DESIGN_HIGH_TIER 完全沒被查容量或送出 WORK，且 hops=0 也能跑完第 1 棒
        self.assertEqual(io.log, [('launch', 'DESIGN_HIGH_TIER'), ('review', 'W1'), ('usage', 'W1'), ('work', 'W1')])
        self.assertTrue(any(e == 'delivered' and d.get('kickoff') is True for e, d in events))

    def test_watermark_then_preparation_without_waiting_for_agent_decision(self):
        io = Robot(self.p)
        io.compression_mark = lambda _: (1, 10)
        rpc = io.rpc
        async def worker(method, session_id, **params):
            if method == 'prompt.submit' and params['text'].startswith(c.WATERMARK):
                self.assertEqual(io.attached, 'A')
                with io.db() as db, db:
                    io.add(db, 'A', 'user', params['text'])
                    io.add(db, 'A', 'assistant', '收到。')
                io.log.append(('watermark','A'))
                return
            if method == 'prompt.submit' and params['text'].startswith(c.PREP):
                with io.db() as db:
                    self.assertEqual(db.execute('SELECT content FROM messages ORDER BY id DESC LIMIT 1').fetchone(),('收到。',))
            return await rpc(method, session_id, **params)
        with patch.object(c,'_import_gateway_client',return_value=(io.connect,None,None)),patch.object(c,'_context_gateway_endpoint',return_value='offline'),patch.object(io,'rpc',worker):
            self.assertEqual(c.drive(io,'A',5,1,observed=(0,None),watermark_notice=True),'B')
        self.assertEqual(io.log,[('watermark','A'),('prepare','A'),('launch','A'),('review','B'),('usage','B'),('work','B')])

    def test_watermark_waits_for_boundary_and_uses_its_own_budget(self):
        io = Robot(self.p); io.n = 4
        with io.db() as db, db: io.add(db, 'A', 'user', 'work still in progress')
        events = []
        def finish(_):
            self.assertEqual(events, [])
            events.append('prior reply finished')
            with io.db() as db, db: io.add(db, 'A', 'assistant', 'work turn finished')
        with patch.object(c.time, 'sleep', side_effect=finish), patch.object(io, 'turn', return_value='收到。') as send:
            with self.assertRaisesRegex(c.Hold, '回合上限'):
                c.drive(io, 'A', 1, 1, watermark_notice=True)
        send.assert_called_once_with('A', c.WATERMARK)
        self.assertEqual(events, ['prior reply finished'])

    def test_watermark_file_change_warns_but_does_not_park(self):
        """第 5 條：水位通知回合改了交棒文件 → 記警告，準備階段重新比對。"""
        io = Robot(self.p); io.compression_mark = lambda _: (1, 10)
        rpc = io.rpc
        async def worker(method, session_id, **params):
            if method == 'prompt.submit' and params['text'].startswith(c.WATERMARK):
                with io.db() as db, db:
                    io.add(db, 'A', 'user', params['text']); io.add(db, 'A', 'assistant', '收到。')
                os.utime(self.p / 'STATUS.md', ns=(1_000_000_000, 1_000_000_000))
                return
            return await rpc(method, session_id, **params)
        before = len(c.WARNINGS)
        with patch.object(c, '_import_gateway_client', return_value=(io.connect, None, None)), \
             patch.object(c, '_context_gateway_endpoint', return_value='offline'), patch.object(io, 'rpc', worker):
            self.assertEqual(c.drive(io, 'A', 5, 1, observed=(0, None), watermark_notice=True), 'B')
        self.assertTrue(any('水位通知回合變更' in w for w in c.WARNINGS[before:]), c.WARNINGS[before:])
        self.assertEqual((self.p / 'completed.txt').read_text(), 'C measured')

    def test_baton_older_than_status_warns_but_hands_off(self):
        """第 6 條：接力檔比進度檔舊 → 記警告，仍交棒。"""
        class OldBaton(Robot):
            async def rpc(self, method, session_id, **params):
                result = await super().rpc(method, session_id, **params)
                if method == 'prompt.submit' and params['text'].startswith(c.PREP):
                    os.utime(self.root / 'relay_baton.md', ns=(1_000_000_000, 1_000_000_000))
                return result
        io = OldBaton(self.p)
        before = len(c.WARNINGS)
        self.assertEqual(self.run_robot(io), 'B')
        self.assertTrue(any('接力檔比進度檔更舊' in w for w in c.WARNINGS[before:]), c.WARNINGS[before:])

    def test_packet_drift_before_launch_warns_but_continues(self):
        """第 7 條：交棒資料在途中變動 → 記警告，沿用先前核對的版本。"""
        io = Robot(self.p)
        original_packet, original_launch = io.packet, io.launch
        state = {'drift': False}
        def drifting():                 # 交棒啟動的瞬間，接力檔被別人改了一行
            pack = original_packet()
            return dict(pack, note=pack['note'] + '\n後補一行') if state['drift'] else pack
        def launch(sid):
            state['drift'] = True
            return original_launch(sid)
        with patch.object(io, 'packet', side_effect=drifting), patch.object(io, 'launch', side_effect=launch):
            before = len(c.WARNINGS)
            self.assertEqual(self.run_robot(io), 'B')
        self.assertTrue(any('交棒前文件有變動' in w or '對齊期間交棒資料有變動' in w
                            or '審核後交棒資料有變動' in w for w in c.WARNINGS[before:]), c.WARNINGS[before:])

    # ------------------------------------------------------------------ 壓縮旋轉
    def rotate(self, io, when='now'):
        """父對話 A 被壓縮，子對話 C 接手。回 C 的 id。"""
        def apply():
            with io.db() as db, db:
                db.execute("UPDATE sessions SET end_reason='compression', ended_at=100 WHERE id='A'")
                db.execute("INSERT INTO sessions(id,cwd,model,parent_session_id,end_reason,started_at,"
                           "ended_at,created_source) VALUES('C',?,?,'A',NULL,99.9,NULL,'desktop')",
                           (str(self.p), 'test-model'))
                io.add(db, 'C', 'assistant', 'child started')
        if when == 'now':
            apply()
        return 'C', apply

    def test_current_session_follows_a_compressed_parent(self):
        io = Robot(self.p)
        self.assertEqual(io.current_session('A'), 'A')
        self.rotate(io)
        self.assertEqual(io.current_session('A'), 'C')

    def test_turn_adopts_the_child_before_dispatch(self):
        io = Robot(self.p); child, _ = self.rotate(io)
        with patch.object(c, '_import_gateway_client', return_value=(io.connect, None, None)), \
             patch.object(c, '_context_gateway_endpoint', return_value='offline'):
            before = len(c.WARNINGS)
            self.assertIn(c.MORE, io.turn('A', c.WORK))
        self.assertEqual(io.sid, child)
        self.assertTrue(any('壓縮' in w for w in c.WARNINGS[before:]), c.WARNINGS[before:])

    def test_delivery_that_lands_in_a_new_child_is_found_by_token(self):
        """壓縮發生在送出途中：原對話看不到訊息，靠 relay-input token 認回。"""
        io = Robot(self.p); rpc = io.rpc; state = {}
        async def worker(method, session_id, **params):
            if method == 'prompt.submit':
                child, apply = self.rotate(io, when='later'); state['child'] = child; apply()
                with io.db() as db, db:
                    io.add(db, child, 'user', params['text'])
                    io.add(db, child, 'assistant', 'done\n' + c.MORE)
                return
            return await rpc(method, session_id, **params)
        with patch.object(c, '_import_gateway_client', return_value=(io.connect, None, None)), \
             patch.object(c, '_context_gateway_endpoint', return_value='offline'), patch.object(io, 'rpc', worker):
            before = len(c.WARNINGS)
            reply = io.turn('A', c.WORK)
        self.assertIn(c.MORE, reply)
        self.assertEqual(io.sid, state['child'])
        self.assertTrue(any('送出訊息落在壓縮後的新對話' in w for w in c.WARNINGS[before:]), c.WARNINGS[before:])

    def test_current_session_ignores_a_child_of_a_live_session(self):
        """開新棒也會留下 parent 指回來的對話；父對話沒被壓縮就不准跟過去。"""
        io = Robot(self.p)
        with io.db() as db, db:
            db.execute("INSERT INTO sessions(id,cwd,model,parent_session_id,end_reason,started_at) "
                       "VALUES('B',?,?,'A',NULL,2)", (str(self.p), 'test-model'))
        self.assertEqual(io.current_session('A'), 'A')

    def test_current_session_takes_the_newest_child(self):
        io = Robot(self.p)
        with io.db() as db, db:
            db.execute("UPDATE sessions SET end_reason='compression' WHERE id='A'")
            for sid, when in (('C1', 2), ('C2', 5)):
                db.execute("INSERT INTO sessions(id,cwd,model,parent_session_id,end_reason,started_at) "
                           "VALUES(?,?,?,'A',NULL,?)", (sid, str(self.p), 'test-model', when))
        self.assertEqual(io.current_session('A'), 'C2')

    def test_switch_session_drops_the_old_watermark_and_keeps_pending_consistent(self):
        """子對話的訊息是複本、id 全新，所以不搬舊 id；待核對的送達紀錄要換目的地。"""
        io = Robot(self.p); io.sid = 'A'; io.supervisor = SimpleNamespace(sid='A')
        io.last = {'A': 7, 'C': 3}; io.pending = {'destination': 'A', 'after': 7, 'input_id': 't'}
        io.args.source_session = 'A'
        io.switch_session('A', 'C')
        self.assertEqual((io.sid, io.supervisor.sid, io.last), ('C', 'C', {'C': 3}))
        self.assertEqual((io.pending['destination'], io.pending['after'], io.args.source_session), ('C', 7, 'C'))

    def test_current_session_follows_two_compression_levels(self):
        io = Robot(self.p)
        with io.db() as db, db:
            db.execute("UPDATE sessions SET end_reason='compression', ended_at=10 WHERE id='A'")
            db.execute("INSERT INTO sessions(id,cwd,model,parent_session_id,end_reason,started_at,ended_at,"
                       "created_source) VALUES('B',?,?,'A','compression',9.8,20,'desktop')", (str(self.p), 'test-model'))
            db.execute("INSERT INTO sessions(id,cwd,model,parent_session_id,end_reason,started_at,ended_at,"
                       "created_source) VALUES('C2',?,?,'B',NULL,19.9,NULL,'desktop')", (str(self.p), 'test-model'))
        self.assertEqual(io.current_session('A'), 'C2')

    def test_current_session_ignores_a_subagent_child(self):
        io = Robot(self.p)
        with io.db() as db, db:
            db.execute("UPDATE sessions SET end_reason='compression', ended_at=10 WHERE id='A'")
            db.execute("INSERT INTO sessions(id,cwd,model,parent_session_id,end_reason,started_at,created_source) "
                       "VALUES('S',?,?,'A',NULL,9.99,'subagent')", (str(self.p), 'test-model'))
            db.execute("INSERT INTO sessions(id,cwd,model,parent_session_id,end_reason,started_at,created_source) "
                       "VALUES('C',?,?,'A',NULL,10.1,'desktop')", (str(self.p), 'test-model'))
        self.assertEqual(io.current_session('A'), 'C')

    def test_compressed_without_a_child_holds(self):
        io = Robot(self.p)
        with io.db() as db, db:
            db.execute("UPDATE sessions SET end_reason='compression', ended_at=10 WHERE id='A'")
            db.execute("INSERT INTO sessions(id,cwd,model,parent_session_id,end_reason,started_at,created_source) "
                       "VALUES('S',?,?,'A',NULL,10,'subagent')", (str(self.p), 'test-model'))
        with self.assertRaises(c.Hold):
            io.current_session('A')

    def test_pending_delivery_survives_rotation(self):
        io = Robot(self.p); io.sid = 'A'
        body = 'work\nrelay-input: tok1'
        self.rotate(io)
        with io.db() as db, db:
            io.add(db, 'C', 'user', body); io.add(db, 'C', 'assistant', 'finished\n' + c.MORE)
        io.pending = {'destination': 'A', 'after': 0, 'input_id': 'tok1'}; io._pending_body = body
        self.assertIn(c.MORE, io.turn('A', 'work'))
        self.assertEqual(io.sid, 'C')
        self.assertIsNone(io.pending)

    def test_locate_delivery_prefers_the_live_session_over_the_flush_copy(self):
        io = Robot(self.p)
        body = 'work\nrelay-input: tok2'
        self.rotate(io)
        with io.db() as db, db:
            io.add(db, 'A', 'user', body)      # in_place=false 會先 flush 進舊對話
            io.add(db, 'C', 'user', body)      # 真正的複本在子對話
        hit = io.locate_delivery('A', 0, body, 'tok2')
        self.assertEqual(hit[1], 'C')

    def test_wait_follows_a_rotation_and_reanchors_by_token(self):
        io = Robot(self.p); io.sid = 'A'
        body = 'work\nrelay-input: tok3'
        self.rotate(io)
        with io.db() as db, db:
            io.add(db, 'C', 'user', body)
        calls = {'n': 0}
        def sleep(_):
            if calls['n'] == 0:
                calls['n'] = 1
                with io.db() as db, db:
                    io.add(db, 'C', 'assistant', 'answer')
        with patch.object(c.time, 'sleep', side_effect=sleep):
            self.assertEqual(io.wait('A', 0, body), 'answer')
        self.assertEqual(io.sid, 'C')

    def test_startup_and_pre_launch_compaction_slim_status_before_new_baton(self):
        """啟動時與交棒開新棒前各自動減肥一次，新棒與送審拿到瘦身版且不觸發漂移警告。"""
        bloated_init = (
            "## 0. 目前位置\n\n- 錨點：W-01\n- Update 1: new\n- Update 2: mid\n- Update 3: old_startup\n\n"
            "## 1. 工單看板\n\n| 編號 | 工單 | 狀態 |\n| --- | --- | --- |\n| W-01 | 範例任務 | ☐ |\n\n"
            "## 2. 原稿（舊複本）\n\n舊原稿內容\n<!-- 原稿結束 -->\n"
        )
        (self.p / 'STATUS.md').write_text(bloated_init, encoding='utf-8')

        class BloatedPrepRobot(Robot):
            def __init__(self, root):
                super().__init__(root)
                self.n = 4
                self.reviewed_status = None

            async def rpc(self, method, session_id, **params):
                res = await super().rpc(method, session_id, **params)
                if method == 'prompt.submit' and params['text'].startswith(c.PREP):
                    (self.root / 'STATUS.md').write_text(
                        "## 0. 目前位置\n\n- Update A: latest\n- Update B: second\n- Update C: drop_pre_launch\n- 錨點：W-01\n\n"
                        "## 0a. Earlier checkpoints\n\n舊檢查點\n\n"
                        "## 1. 工單看板\n\n| 編號 | 工單 | 狀態 |\n| --- | --- | --- |\n| W-01 | 範例任務 | ☑ |\n",
                        encoding='utf-8',
                    )
                    os.utime(self.root / 'STATUS.md', ns=(2_000_000_000, 2_000_000_000))
                    os.utime(self.root / 'relay_baton.md', ns=(3_000_000_000, 3_000_000_000))
                return res

            def review(self, packet, alignment):
                self.reviewed_status = packet['status']
                return super().review(packet, alignment)

        io = BloatedPrepRobot(self.p)
        events = []
        warn_before = len(c.WARNINGS)
        with patch.object(c, '_import_gateway_client', return_value=(io.connect, None, None)), \
             patch.object(c, '_context_gateway_endpoint', return_value='offline'):
            self.assertEqual(c.drive(io, 'A', 5, 1, record=lambda e, **kw: events.append((e, kw))), 'B')

        stages = [kw['stage'] for e, kw in events if e == 'status_compacted']
        self.assertEqual(stages, ['startup', 'pre_launch'])
        self.assertNotIn('drop_pre_launch', io.reviewed_status)
        self.assertNotIn('0a. Earlier checkpoints', io.reviewed_status)
        self.assertIn('- 錨點：W-01', io.reviewed_status)
        history = (self.p / '_out' / 'status_history.md').read_text(encoding='utf-8')
        for archived_piece in ('old_startup', '舊原稿內容', 'drop_pre_launch', '舊檢查點'):
            self.assertIn(archived_piece, history)
        drift_warns = [w for w in c.WARNINGS[warn_before:] if '交棒' in w and '變動' in w]
        self.assertEqual(drift_warns, [])

    def test_blocked_initial_grant_does_not_compact_status(self):
        """未授權或含停止開關時，啟動階段不得改寫 STATUS.md。"""
        raw = "## 0. 目前位置\n\n- Update 1\n\n## 2. 原稿\n\n舊複本\n<!-- 原稿結束 -->\n"
        (self.p / 'STATUS.md').write_text(raw, encoding='utf-8')
        baton = self.p / 'relay_baton.md'
        baton.write_text('#停止以下自動流程。\n' + baton.read_text(encoding='utf-8'), encoding='utf-8')
        io = Robot(self.p)
        with self.assertRaises(c.Hold):
            self.run_robot(io)
        self.assertEqual((self.p / 'STATUS.md').read_text(encoding='utf-8'), raw)
        self.assertFalse((self.p / '_out' / 'status_history.md').exists())

    def test_uppercase_sys_files_full_handoff_and_compact(self):
        """全大寫 AGENT.MD 與 STATUS.MD 完整走完啟動、減肥歸檔、交棒與完成。"""
        (self.p / 'AGENT.md').unlink()
        (self.p / 'STATUS.md').unlink()
        (self.p / 'AGENT.MD').write_text(f'CWD: {self.p}\n只做範例檢查', encoding='utf-8')
        bloated_upper = (
            "## 0. 目前位置\n\n- 錨點：UP-H1\n- Update 1: new\n- Update 2: mid\n- Update 3: old_upper\n\n"
            "## 1. 工單看板\n\n| 編號 | 工單 | 狀態 |\n| --- | --- | --- |\n| W-01 | 範例任務 | ☐ |\n\n"
            "## 2. 原稿（舊複本）\n\n舊大寫原稿\n<!-- 原稿結束 -->\n"
        )
        (self.p / 'STATUS.MD').write_text(bloated_upper, encoding='utf-8')

        class UpperRobot(Robot):
            def __init__(self, root):
                super().__init__(root)
                self.n = 4

            async def rpc(self, method, session_id, **params):
                if method == 'prompt.submit' and params['text'].startswith(c.PREP):
                    with self.db() as db, db:
                        self.add(db, session_id, 'user', params['text'])
                        self.log.append(('prepare', session_id))
                        (self.root / 'STATUS.MD').write_text(
                            "## 0. 目前位置\n\n- 錨點：UP-H1\n- Update 1: latest\n",
                            encoding='utf-8',
                        )
                        p = self.root / 'relay_baton.md'
                        p.write_text(p.read_text(encoding='utf-8').replace('待測', '已測 A 和 B；下一步測 C'), encoding='utf-8')
                        os.utime(self.root / 'STATUS.MD', ns=(2_000_000_000, 2_000_000_000))
                        os.utime(p, ns=(3_000_000_000, 3_000_000_000))
                        self.add(db, session_id, 'assistant', self.tag)
                    return
                return await super().rpc(method, session_id, **params)

        io = UpperRobot(self.p)
        io.sid = 'A'
        io.args.turns = 5
        io.args.handoffs = 1
        io.args.seconds = 60
        journal_path = self.p / '_out' / 'upper.jsonl'
        (self.p / '_out').mkdir(parents=True, exist_ok=True)
        def record(e, **d):
            with journal_path.open('a', encoding='utf-8') as f:
                f.write(json.dumps(dict(event=e, **d), ensure_ascii=False) + '\n')
        sup = io.supervisor = c.RelaySupervisor(io, journal_path, record)
        with patch.object(c, '_import_gateway_client', return_value=(io.connect, None, None)), \
             patch.object(c, '_context_gateway_endpoint', return_value='offline'):
            self.assertEqual(c.drive(io, 'A', 5, 1, record=record, supervisor=sup), 'B')
        sup.save('completed', 'segment_done')
        journal_events = [json.loads(line)['event'] for line in journal_path.read_text(encoding='utf-8').splitlines() if line.strip()]
        self.assertIn('segment_completed', journal_events)
        self.assertEqual(journal_events[-1], 'completed')
        names = {p.name for p in self.p.iterdir()}
        self.assertIn('STATUS.MD', names)
        self.assertIn('AGENT.MD', names)
        history = (self.p / '_out' / 'status_history.md').read_text(encoding='utf-8')
        self.assertIn('old_upper', history)
        self.assertIn('舊大寫原稿', history)

if __name__=='__main__':unittest.main()
