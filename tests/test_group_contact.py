import ast
import json
import os
import re
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

import voicedate


class RequestContact(unittest.TestCase):
    def setUp(self):
        # Load only pure handlers, without starting Telegram, queues or billing workers.
        tree = ast.parse(Path('bot.py').read_text())
        names = {'mate_room_url', 'swap_home', 'current_mate_member', 'request_mate', 'reveal_request_mate', 'order_group_keyboard', 'mate_profile_page', 'voice_outcome'}
        tree.body = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in names]
        for node in tree.body:
            node.decorator_list = []
        self.bot = Mock()
        self.bot.get_chat_member.return_value.status = 'member'
        self.order = (42, 'M000023', 3, 4, 'Sunny', 'source')
        self.conn = Mock()
        self.conn.cursor.return_value.fetchall.return_value = [self.order]
        self.env = dict(re=re, IS_STAGING=False, bot=self.bot, get_conn=lambda:self.conn,
                        group_contact=Mock(return_value='+12025550123'), log=Mock(),
                        group_profile=Mock(return_value=None), RENDER_EXTERNAL_URL='https://example.com',
                        WebAppInfo=Mock(), verify_telegram_webapp_user=Mock(return_value=(4, {})),
                        request=NS(method='POST', form={}), jsonify=lambda data=None, **kw: data or kw,
                        InlineKeyboardMarkup=Mock, InlineKeyboardButton=Mock())
        exec(compile(tree, 'bot.py', 'exec'), self.env)
        self.call = NS(id='callback', data='requestmate_42', from_user=NS(id=4),
                       message=NS(chat=NS(id=-10012345, type='supergroup')))

    @patch.dict(os.environ, {"VOICEDATE_SWAP_HANDOFF_KEY_V1": "x"*40})
    def test_swapper_home_scope(self):
        import hashlib
        import hmac
        import time

        self.env.update(json=json, time=time, hmac=hmac, hashlib=hashlib)
        r = self.env['request']
        raw = json.dumps(dict(actor=4, ts=int(time.time()))).encode()
        r.get_data=lambda:raw
        r.headers={}
        r.content_length=len(raw)
        self.assertEqual(self.env['swap_home']()[1],403)
        r.headers["X-Swap-Proof"]=hmac.new(b"x"*40,b"home:"+raw,hashlib.sha256).hexdigest()
        self.conn.cursor.return_value.fetchall.return_value=[
            (42,'IN_CHAT',-10012345,'Sunny','12.10.2026 17:00','18:00','Incall'),
            (46,'ASSIGNED',None,None,None,'bad','unknown'),
        ]
        result=self.env['swap_home']()
        self.assertEqual(result[1],200)
        self.assertEqual(self.conn.cursor.return_value.execute.call_args.args[1],(4,))
        self.assertEqual(result[0]['orders'][0]['url'],'https://t.me/c/12345/1')
        self.assertIsNone(result[0]['orders'][1]['url'])
        self.assertIsNone(result[0]['orders'][1]['end'])
        self.assertEqual(result[0]['orders'][0]['persona'], 'Sunny')
        self.assertEqual(set(result[0]['orders'][0]), {'id','state','url','persona','start','end','format'})

        self.env.update(format_money=lambda n: f"{n:.2f}",period_condition=lambda p: ("TRUE",p))
        cur=self.conn.cursor.return_value
        def report(view,page=0):
            nonlocal raw
            raw=json.dumps(dict(actor=4,ts=int(time.time()),view=view,period="30d",page=page)).encode()
            r.content_length=len(raw)
            r.headers["X-Swap-Proof"]=hmac.new(b"x"*40,b"home:"+raw,hashlib.sha256).hexdigest()
            return self.env["swap_home"]()
        cur.fetchall.side_effect=[[],[("Emily",4,2,300,1),("Jane",2,1,100,0)]]
        stats=report("stats")[0]["report"]
        self.assertEqual((stats["accepted"],stats["value"],stats["revenue"],stats["disputes"]),(6,3,"400.00",1))
        self.assertIn("o.master_telegram_id=%s",cur.execute.call_args.args[0])
        cur.fetchall.side_effect=[[],[(9,"Emily","DONE","GIFT",200,"date",None,None,None,21)]]
        history=report("history",1)[0]["report"]
        self.assertEqual(cur.execute.call_args.args[1],(4,20))
        self.assertIn("o.voice_source",cur.execute.call_args.args[0])
        self.assertEqual(history["rows"][0]["amount"],"200.00")
        cur.fetchall.side_effect=[[]]
        self.assertEqual(report("history",-1)[1],400)

    def test_exact_group_only(self):
        self.env['order_group_keyboard'](42,-10012345)
        self.env['InlineKeyboardButton'].assert_any_call('Mate ID · M000023',url='https://t.me/Swapdatebot/mateprofile?startapp=m_12345_42')
        self.env['reveal_request_mate'](self.call)
        self.assertEqual(self.conn.cursor.return_value.execute.call_args.args[1],(-10012345,12345))
        self.bot.answer_callback_query.assert_called_once_with('callback',url='https://t.me/Swapdatebot/mateprofile?startapp=m_12345_42',cache_time=0)
        self.bot.send_message.assert_not_called()

    def test_add_note_only_assigned_member(self):
        page = self.env["mate_profile_page"]
        form = self.env["request"].form
        form.update(action="add", text="  Private  ", nonce="a"*32, name="spoof")
        self.env["verify_telegram_webapp_user"].return_value = (4, {"username":"real"})
        lookup = self.env["group_profile"]
        lookup.return_value = {"notes":[]}
        self.assertEqual(page("-10012345", 42)[1], 200)
        lookup.assert_called_once_with(self.order, 4, 0, {"name":"@real","text":"Private","nonce":"a"*32})
        lookup.reset_mock()
        form["action"]="delete"
        self.assertEqual(page("-10012345", 42)[1], 400)
        form.update(action="add",text="   ")
        self.assertEqual(page("-10012345", 42)[1], 400)
        form["text"]="Private"
        self.bot.get_chat_member.return_value.status="left"
        self.assertEqual(page("-10012345", 42)[1], 403)
        self.bot.get_chat_member.return_value.status="member"
        self.env["verify_telegram_webapp_user"].return_value = (3, {})
        self.assertEqual(page("-10012345", 42)[1], 403)
        lookup.assert_not_called()
        self.bot.send_message.assert_not_called()

    def test_committed_outcomes(self):
        read = self.env["voice_outcome"]
        for payment, state, event in [
            ("NO_GIFT", "IN_CHAT", None), ("DISPUTE", "DISPUTE", "disputed"),
            ("NO_GIFT", "DISPUTE", "disputed"), ("GIFT", "DISPUTE", "value"),
            ("PAID", "DONE", "value"),
        ]:
            self.conn.cursor.return_value.fetchone.return_value = self.order + (payment, state)
            self.assertEqual(read(42), (event, self.order) if event else None)
        self.env["IS_STAGING"] = True
        self.assertIsNone(read(42))

    def test_private_profile(self):
        data = dict(contact='+12025550123', persona='Dana', chats=2, received=7, sent=5,
                    identity=dict(name='Alex', phone='+12025550123', username='alex_example'),
                    notes=[{'body': 'Private text'}])
        self.env['group_profile'].return_value = data
        mate = NS(callback_data=self.call.data)
        gift = NS(callback_data='gift_42')
        self.call.message.reply_markup = NS(keyboard=[[mate], [gift]])
        self.call.message.message_id = 7
        self.env['reveal_request_mate'](self.call)
        self.bot.edit_message_reply_markup.assert_called_once()
        self.assertEqual(mate.url, 'https://t.me/Swapdatebot/mateprofile?startapp=m_12345_42')
        self.assertIsNone(mate.callback_data)
        self.assertEqual(gift.callback_data, 'gift_42')
        self.bot.send_message.assert_not_called()
        self.env['group_profile'].assert_not_called()
        page = self.env['mate_profile_page']
        self.assertEqual(page('-10012345', 42)[0], data)
        self.assertEqual(page('-10012345', 43)[1], 403)
        self.env['verify_telegram_webapp_user'].return_value = (5, {})
        public = dict(data, contact=None, identity={'name':'Alex'}, notes=[], can_contact=False)
        self.env['group_profile'].return_value = public
        self.assertEqual(page('-10012345', 42)[0], public)
        self.bot.get_chat_member.return_value.status = 'restricted'
        self.bot.get_chat_member.return_value.is_member = True
        self.call.from_user.id = 5
        self.env['reveal_request_mate'](self.call)
        self.bot.send_message.assert_not_called()
        self.assertIn('startapp=m_12345_42', self.bot.answer_callback_query.call_args.kwargs['url'])
        self.bot.get_chat_member.return_value.is_member = False
        self.assertEqual(page('-10012345', 42)[1], 403)
        self.env['verify_telegram_webapp_user'].return_value = (4, {})
        self.bot.get_chat_member.return_value.status = 'left'
        self.assertEqual(page('-10012345', 42)[1], 403)
        self.bot.get_chat_member.return_value.status = 'member'
        self.conn.cursor.return_value.fetchall.return_value = []
        self.assertEqual(page('-10012345', 42)[1], 403)

    @patch.dict(os.environ, {'VOICEDATE_SWAP_HANDOFF_KEY_V1':'x'*40})
    @patch('voicedate.HTTPSConnection')
    def test_profile_service(self, connect):
        self.assertIsNone(voicedate.group_profile(self.order, 5, note={"text":"no"}))
        connect.assert_not_called()
        r = connect.return_value.getresponse.return_value
        r.status = 200
        r.read.return_value = b'{"mate":"M000023","notes":[]}'
        self.assertEqual(voicedate.group_profile(self.order, 5)["mate"], "M000023")
        self.assertEqual(json.loads(connect.return_value.request.call_args.kwargs["body"])["actor"], 5)
        self.assertEqual(voicedate.group_profile(self.order, 4)["mate"], "M000023")
        self.assertEqual(connect.return_value.request.call_args.args[1], "/integrations/swap/group-profile")
        note = dict(text="Private", name="Tester", nonce="a"*32)
        self.assertEqual(voicedate.group_profile(self.order, 4, 0, note)["mate"], "M000023")
        self.assertEqual(connect.return_value.request.call_args.args[1], "/integrations/swap/group-note")
        self.assertEqual(json.loads(connect.return_value.request.call_args.kwargs["body"])["text"], "Private")
        r.read.return_value = b'{"mate":"M000024","notes":[]}'
        self.assertIsNone(voicedate.group_profile(self.order, 4))

    def test_wrong_order_and_nonmember(self):
        self.call.data='requestmate_43'
        self.env['reveal_request_mate'](self.call)
        self.call.data='requestmate_42'
        self.bot.get_chat_member.return_value.status='left'
        self.env['reveal_request_mate'](self.call)
        self.env['group_contact'].assert_not_called()

    @patch.dict(os.environ, {'VOICEDATE_SWAP_HANDOFF_KEY_V1':'x'*40})
    @patch('voicedate.HTTPSConnection')
    def test_contact_response(self, connect):
        response=connect.return_value.getresponse.return_value
        response.status=200
        response.read.return_value=b'{"contact":"@contact"}'
        self.assertEqual(voicedate.group_contact(self.order,4),'@contact')
        self.assertEqual(json.loads(connect.return_value.request.call_args.kwargs['body'])['assigned'],4)
        response.status=404
        self.assertIsNone(voicedate.group_contact(self.order,4))


class AcceptedGroup(unittest.TestCase):
    @patch.object(voicedate, "signing_key", return_value=b"k"*32)
    @patch.object(voicedate.time, "sleep")
    @patch.object(voicedate, "HTTPSConnection")
    def test_retry(self, connection, sleep, key):
        order = (75, "M000023", 1, 9, "Dana", "signed")
        url = "https://t.me/+example_group"
        self.assertFalse(voicedate.publish_invite((*order[:5], None), url))
        connection.assert_not_called()
        connection.return_value.getresponse.side_effect = [OSError(), NS(status=200)]
        self.assertTrue(voicedate.publish_invite(order, url))
        request = connection.return_value.request
        self.assertEqual(request.call_count, 2)
        self.assertEqual(request.call_args.args, ("POST", "/integrations/swap/accepted"))
        data = json.loads(request.call_args.kwargs["body"])
        self.assertEqual((data["source"], data["order"], data["invite"]), ("signed", 75, url))

    @patch.object(voicedate, "signing_key", return_value=b"k"*32)
    @patch.object(voicedate, "HTTPSConnection")
    def test_progress(self, connection, key):
        connection.return_value.getresponse.return_value.status = 200
        for event, assigned, actor in [("submitted", None, 1), ("assigned", 9, 9), ("disputed", 9, 9), ("value", 9, 9)]:
            order = (75, "M000023", 1, assigned, None, "signed")
            self.assertTrue(voicedate.publish_event(order, event))
            call = connection.return_value.request.call_args
            self.assertEqual(call.args[1], "/integrations/swap/" + event)
            data = json.loads(call.kwargs["body"])
            self.assertEqual((data["actor"], data["invite"]), (actor, ""))
