import os
import tempfile
import unittest
from unittest.mock import patch
from guard import ApiError, Config, State, UPDATE_TYPES, tick


def msg(update, mid, seconds, sender=2, chat=2, *, text="Hello", connection="bc", chat_type="private", bot=None):
    value={"business_connection_id":connection,"chat":{"id":chat,"type":chat_type},
           "from":{"id":sender},"message_id":mid,"date":seconds,"text":text}
    if bot is not None:
        value["sender_business_bot"]={"id":bot}
    return {"update_id":update,"business_message":value}


class Fake:
    def __init__(self, batches=None, rights=True, fail_send=False):
        self.batches=list(batches or [])
        self.methods=[]
        self.rights=rights
        self.fail_send=fail_send

    def call(self, method, **kw):
        self.methods.append((method,kw))
        if method=="getUpdates":
            return self.batches.pop(0) if self.batches else []
        if method=="getBusinessConnection":
            return {"id":"bc","user":{"id":1},"is_enabled":True,"rights":{"can_reply":self.rights}}
        if method=="sendMessage":
            if self.fail_send: raise ApiError("timed out")
            return {"message_id":500}
        raise AssertionError(method)


class Tests(unittest.TestCase):
    def setUp(self):
        self.config=Config(1,"bc",{2:"An automatic acknowledgement",3:"Another approved reply"})
        self.state=State(":memory:",self.config)

    def seed(self):
        self.state.ingest([msg(1,10,1000)],1000)

    def tick_at(self, second, api=None, live=False):
        api=api or Fake()
        with patch("guard.time.time",return_value=second):
            return tick(api,self.state,live)

    def test_exact_ten_minutes(self):
        self.seed()
        self.assertEqual(self.tick_at(1599),[])
        self.assertEqual(self.tick_at(1600),["would_reply"])

    def test_owner_reply_cancels(self):
        self.seed()
        self.state.ingest([msg(2,11,1590,sender=1)],1590)
        self.assertEqual(self.tick_at(1600),[])

    def test_rechecks_during_final_send_window(self):
        self.seed()
        api=Fake([[],[msg(2,11,1600,sender=1)],[]])
        self.assertEqual(self.tick_at(1600,api,True),[])
        self.assertNotIn("sendMessage",[method for method,_ in api.methods])

    def test_duplicate_and_burst_make_one_decision(self):
        self.seed()
        self.state.ingest([msg(1,10,1000),msg(2,11,1050)],1050)
        row=self.state.due(1600)[0]
        self.assertEqual((row["due"],row["target"]),(1600,11))
        self.assertEqual(self.tick_at(1600),["would_reply"])
        self.assertEqual(self.tick_at(1601),[])

    def test_allowlist_private_connection_only(self):
        self.state.ingest([
            msg(1,10,1000,chat=99,sender=99),msg(2,20,1000,connection="elsewhere"),
            msg(3,30,1000,chat_type="group"),msg(4,40,1000,chat=3,sender=3)
        ],1000)
        self.assertEqual([x["id"] for x in self.state.due(1600)],[3])

    def test_ignores_outgoing_business_bot_as_incoming(self):
        self.state.ingest([msg(1,10,1000,bot=888)],1000)
        self.assertEqual(self.tick_at(1600),[])

    def test_rejects_stale_and_nontext(self):
        self.state.ingest([msg(1,10,1000),msg(2,11,5000,text="")],5000)
        self.assertEqual(self.tick_at(5600),[])

    def test_new_owner_update_prevents_late_old_incoming(self):
        self.state.ingest([msg(1,12,1050,sender=1),msg(2,10,1000)],1060)
        self.assertEqual(self.tick_at(1600),[])

    def test_deletion_before_deadline(self):
        self.seed()
        self.state.ingest([{"update_id":2,"deleted_business_messages":{"business_connection_id":"bc",
            "chat":{"id":2},"message_ids":[10]}}],1500)
        self.assertEqual(self.tick_at(1600),[])

    def test_dry_run_never_sends(self):
        self.seed()
        api=Fake()
        self.assertEqual(self.tick_at(1600,api),["would_reply"])
        self.assertEqual([method for method,_ in api.methods],["getUpdates"])
        self.assertEqual(api.methods[0][1]["allowed_updates"],UPDATE_TYPES)

    def test_requires_current_send_rights(self):
        self.seed()
        api=Fake(rights=False)
        self.assertEqual(self.tick_at(1600,api,True),["permission_denied"])
        self.assertNotIn("sendMessage",[m for m,_ in api.methods])

    def test_verified_connection_sends_only_approved_text(self):
        self.seed()
        api=Fake()
        self.assertEqual(self.tick_at(1600,api,True),["sent"])
        send=[x for m,x in api.methods if m=="sendMessage"]
        self.assertEqual(len(send),1)
        self.assertEqual(send[0]["text"],self.config.replies[2])
        self.assertEqual(send[0]["chat_id"],2)

    def test_uncertain_send_is_never_retried(self):
        self.seed()
        api=Fake(fail_send=True)
        self.assertEqual(self.tick_at(1600,api,True),["send_failed_or_uncertain"])
        self.assertEqual(self.tick_at(1601,api,True),[])
        self.assertEqual(sum(m=="sendMessage" for m,_ in api.methods),1)

    def test_state_survives_restart(self):
        with tempfile.TemporaryDirectory() as d:
            p=os.path.join(d,"db.sqlite")
            state=State(p,self.config)
            state.ingest([msg(1,10,1000)],1000)
            state.db.close()
            state=State(p,self.config)
            self.assertEqual(state.offset,2)
            self.assertEqual(state.due(1600)[0]["target"],10)
            state.db.close()

    def test_arm_time_excludes_preapproval_messages(self):
        self.state=State(":memory:",Config(1,"bc",{2:"preset"},arm_from=1050))
        self.seed()
        self.assertEqual(self.tick_at(1600),[])

    def test_poll_failure_defers_without_claim_or_send(self):
        self.seed()
        class Broken(Fake):
            def call(self, method, **kw):
                if method=="getUpdates": raise ApiError("connection down")
                return super().call(method,**kw)
        api=Broken()
        with self.assertRaises(ApiError): self.tick_at(1600,api,True)
        self.assertTrue(self.state.due(1600))
        self.assertEqual(api.methods,[])


    def test_owner_notice_excludes_chat_text_and_uses_plain_bot_dm(self):
        self.state=State(":memory:",Config(1,"bc",{2:"preset"},notify_owner=True,labels={2:"Test alias"}))
        self.state.ingest([msg(1,10,1000,text="private chat text")],1000)
        api=Fake()
        self.assertEqual(self.tick_at(1600,api,True),["sent","owner_notified"])
        sends=[x for m,x in api.methods if m=="sendMessage"]
        self.assertEqual([x["chat_id"] for x in sends],[2,1])
        self.assertNotIn("business_connection_id",sends[1])
        self.assertNotIn("private chat text",sends[1]["text"])
        self.assertNotIn("preset",sends[1]["text"])
        self.assertIn("Test alias",sends[1]["text"])

    def test_dry_run_never_notifies_even_if_configured(self):
        self.state=State(":memory:",Config(1,"bc",{2:"preset"},notify_owner=True))
        self.seed()
        api=Fake()
        self.assertEqual(self.tick_at(1600,api),["would_reply"])
        self.assertNotIn("sendMessage",[m for m,_ in api.methods])
        self.assertEqual(self.state.followups(),[])

    def test_durable_followup_clears_only_with_manual_reply(self):
        self.seed()
        self.assertEqual(self.tick_at(1600,Fake(),True),["sent"])
        self.assertEqual(self.state.followups(),[{"chat":"2","sent_at":1600}])
        self.state.ingest([msg(2,11,1601,sender=1,bot=888)],1601)
        self.assertEqual(len(self.state.followups()),1)
        self.state.ingest([msg(3,12,1650,sender=1)],1650)
        self.assertEqual(self.state.followups(),[])

    def test_failed_notice_does_not_remove_followup_or_retry(self):
        self.state=State(":memory:",Config(1,"bc",{2:"preset"},notify_owner=True))
        self.seed()
        class NoticeFail(Fake):
            def call(self, method, **kw):
                if method=="sendMessage" and kw["chat_id"]==1:
                    self.methods.append((method,kw))
                    raise ApiError("notice timed out")
                return super().call(method,**kw)
        api=NoticeFail()
        self.assertEqual(self.tick_at(1600,api,True),["sent","owner_notice_failed"])
        self.assertEqual(self.tick_at(1601,api,True),[])
        self.assertEqual(len(self.state.followups()),1)
        self.assertEqual(sum(m=="sendMessage" for m,_ in api.methods),2)


if __name__=="__main__":
    unittest.main()
