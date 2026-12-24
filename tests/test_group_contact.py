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
        names = {'request_mate', 'reveal_request_mate', 'order_group_keyboard'}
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
                        InlineKeyboardMarkup=Mock, InlineKeyboardButton=Mock())
        exec(compile(tree, 'bot.py', 'exec'), self.env)
        self.call = NS(id='callback', data='requestmate_42', from_user=NS(id=4),
                       message=NS(chat=NS(id=-10012345, type='supergroup')))

    def test_exact_group_only(self):
        self.env['order_group_keyboard'](42,-10012345)
        self.env['InlineKeyboardButton'].assert_any_call('Mate ID · M000023',callback_data='requestmate_42')
        self.env['reveal_request_mate'](self.call)
        self.assertEqual(self.conn.cursor.return_value.execute.call_args.args[1],(-10012345,12345))
        self.bot.answer_callback_query.assert_called_once_with('callback','+12025550123',show_alert=True,cache_time=0)
        self.bot.send_message.assert_not_called()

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
        for event, assigned, actor in [("submitted", None, 1), ("assigned", 9, 9)]:
            order = (75, "M000023", 1, assigned, None, "signed")
            self.assertTrue(voicedate.publish_event(order, event))
            call = connection.return_value.request.call_args
            self.assertEqual(call.args[1], "/integrations/swap/" + event)
            data = json.loads(call.kwargs["body"])
            self.assertEqual((data["actor"], data["invite"]), (actor, ""))
