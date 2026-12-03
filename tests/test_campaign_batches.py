import json
import os
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch
import test_analytics_security as fixtures
from app import db
from app.models import CommunicationCampaign, CampaignRecipient, LapsedPolicy
from app.services.whatsapp_campaign_engine import process_scheduled_campaigns


class CampaignBatchTests(unittest.TestCase):
    setUp=fixtures.AnalyticsSecurityTests.setUp
    tearDown=fixtures.AnalyticsSecurityTests.tearDown
    login=fixtures.AnalyticsSecurityTests.login

    def seed(self):
        c=CommunicationCampaign(name='Exact batch',message_body='Test',audience_type='group',branch='A',
            template_status='Approved',created_by_id=self.user_ids['admin'])
        policies=[LapsedPolicy(initials='Batch',surname=str(i),branch='A',cell_number='082100'+str(i).zfill(4)) for i in range(20)]
        db.session.add_all([c]+policies);db.session.flush()
        # A previously saved large selection must never expand a new five/ten batch.
        for p in policies:
            db.session.add(CampaignRecipient(campaign_id=c.id,lapsed_policy_id=p.id,secure_token='batch-'+str(p.id)))
        db.session.commit();cid=c.id;ids=[p.id for p in policies]
        self.login('admin')
        return cid,ids

    def queue(self,cid,ids,**extra):
        with patch('app.routes.communications._refresh_template_status',return_value=SimpleNamespace(ok=True)):
            return self.client.post(f'/communications/{cid}/queue-selection',data={'policy_ids':list(map(str,ids)),**extra})

    def assert_batch(self,size):
        cid,ids=self.seed()
        self.assertEqual(self.queue(cid,ids[:size]).status_code,302)
        c=db.session.get(CommunicationCampaign,cid)
        self.assertEqual(len(json.loads(c.send_recipient_ids_json)),size)
        called=[]
        def send(c,r,channel, **kwargs):
            called.append(r.lapsed_policy_id);r.whatsapp_status='Delivered';return True,''
        with patch('app.routes.communications._refresh_template_status',return_value=SimpleNamespace(ok=True)),patch('app.routes.communications._send_to_recipient',side_effect=send):
            process_scheduled_campaigns();process_scheduled_campaigns()
        self.assertEqual(set(called),set(ids[:size]));self.assertEqual(len(called),size)
        self.assertEqual(CampaignRecipient.query.filter_by(campaign_id=cid,whatsapp_status='Not Sent').count(),20-size)
        page=self.client.get(f'/communications/{cid}').data
        self.assertIn(b'campaign-sent',page)
        # A second batch can reuse the campaign while sent clients are skipped.
        self.queue(cid,ids[:size])
        self.assertEqual(db.session.get(CommunicationCampaign,cid).queue_status,'completed')

    def test_scheduled_send_is_bounded_and_will_not_repeat_first_batch_failures(self):
        campaign_id, policy_ids = self.seed()
        self.queue(campaign_id, policy_ids[:17])
        calls = []

        def send(campaign, recipient, channel, **kwargs):
            calls.append(recipient.lapsed_policy_id)
            if recipient.lapsed_policy_id == policy_ids[0]:
                recipient.whatsapp_status = 'Failed'
                return False, 'synthetic provider rejection'
            if recipient.lapsed_policy_id == policy_ids[1]:
                recipient.whatsapp_status = 'Held'
                return False, 'synthetic consent hold'
            recipient.whatsapp_status = 'Delivered'
            return True, None

        with patch.dict(os.environ, {'WHATSAPP_SEND_BATCH_SIZE': '10'}), \
             patch('app.routes.communications._refresh_template_status', return_value=SimpleNamespace(ok=True)), \
             patch('app.routes.communications._send_to_recipient', side_effect=send):
            process_scheduled_campaigns()
            self.assertEqual(calls, policy_ids[:10])
            campaign = db.session.get(CommunicationCampaign, campaign_id)
            self.assertEqual(campaign.queue_status, 'queued')
            self.assertIsNotNone(campaign.send_batch_cursor_id)
            self.assertIsNotNone(campaign.sent_at)
            process_scheduled_campaigns()
            self.assertEqual(campaign.queue_status, 'held')
            self.assertIsNone(campaign.send_batch_cursor_id)
            self.assertEqual(process_scheduled_campaigns()['processed'], 0)
        self.assertEqual(calls, policy_ids[:17])
        self.assertEqual(CampaignRecipient.query.filter_by(campaign_id=campaign_id, whatsapp_status='Delivered').count(), 15)
        self.assertEqual(CampaignRecipient.query.filter_by(campaign_id=campaign_id, whatsapp_status='Not Sent').count(), 3)

    def test_recovery_keeps_uncertain_attempt_and_continues_only_with_remaining_contacts(self):
        campaign_id, policy_ids = self.seed()
        self.queue(campaign_id, policy_ids[:6])
        calls = []

        def send(campaign, recipient, channel, **kwargs):
            calls.append(recipient.lapsed_policy_id)
            if recipient.lapsed_policy_id == policy_ids[1]:
                raise SystemExit('synthetic restart before provider confirmation')
            recipient.whatsapp_status = 'Sent'
            return True, None

        with patch.dict(os.environ, {'WHATSAPP_SEND_BATCH_SIZE': '2'}), \
             patch('app.routes.communications._refresh_template_status', return_value=SimpleNamespace(ok=True)), \
             patch('app.routes.communications._send_to_recipient', side_effect=send):
            with self.assertRaises(SystemExit):
                process_scheduled_campaigns()
            self.assertEqual(calls, policy_ids[:2])
            self.assertEqual(db.session.get(CommunicationCampaign, campaign_id).queue_status, 'processing')
            db.session.remove()
            process_scheduled_campaigns()
            self.assertEqual(calls, policy_ids[:4])
            process_scheduled_campaigns()
            self.assertEqual(calls, policy_ids[:6])
            self.assertEqual(process_scheduled_campaigns()['processed'], 0)
        self.assertEqual(db.session.get(CommunicationCampaign, campaign_id).queue_status, 'held')
        self.assertEqual(CampaignRecipient.query.filter_by(campaign_id=campaign_id, whatsapp_status='Sending').count(), 1)

    def test_worker_holds_duplicate_number_when_an_older_attempt_is_uncertain(self):
        campaign_id, policy_ids = self.seed()
        campaign = db.session.get(CommunicationCampaign, campaign_id)
        earlier = CampaignRecipient.query.filter_by(campaign_id=campaign_id, lapsed_policy_id=policy_ids[0]).one()
        duplicate = CampaignRecipient.query.filter_by(campaign_id=campaign_id, lapsed_policy_id=policy_ids[1]).one()
        duplicate.policy.cell_number = '+27 82 100 0000'
        earlier.whatsapp_status = 'Sending'
        campaign.send_recipient_ids_json = json.dumps([duplicate.id])
        campaign.status = 'Scheduled'
        campaign.queue_status = 'queued'
        campaign.scheduled_at = datetime.utcnow()
        db.session.commit()
        with patch('app.routes.communications._refresh_template_status', return_value=SimpleNamespace(ok=True)), \
             patch('app.routes.communications.send_whatsapp_template_image') as provider:
            process_scheduled_campaigns()
            provider.assert_not_called()
        self.assertEqual(earlier.whatsapp_status, 'Sending')
        self.assertEqual(duplicate.whatsapp_status, 'Held')
        self.assertEqual(campaign.queue_status, 'held')

    def test_slow_attempts_yield_and_leave_uncertain_messages_for_review(self):
        campaign_id, policy_ids = self.seed()
        self.queue(campaign_id, policy_ids[:5])
        clock = [0]
        attempted = []

        def send(campaign, recipient, channel, **kwargs):
            attempted.append(recipient.lapsed_policy_id)
            clock[0] += 21
            return (None, 'synthetic missing provider confirmation') if len(attempted) == 1 else (True, None)

        with (
            patch('app.services.whatsapp_campaign_engine.monotonic', side_effect=lambda: clock[0]),
            patch('app.routes.communications._refresh_template_status', return_value=SimpleNamespace(ok=True)),
            patch('app.routes.communications._send_to_recipient', side_effect=send),
        ):
            process_scheduled_campaigns()
            self.assertEqual(attempted, policy_ids[:2])
            campaign = db.session.get(CommunicationCampaign, campaign_id)
            self.assertEqual(campaign.queue_status, 'queued')
            process_scheduled_campaigns()
            self.assertEqual(attempted, policy_ids[:4])
            process_scheduled_campaigns()
            self.assertEqual(attempted, policy_ids[:5])
            self.assertEqual(campaign.queue_status, 'held')
        self.assertEqual(CampaignRecipient.query.filter_by(campaign_id=campaign_id, whatsapp_status='Sending').count(), 1)
        self.assertEqual(CampaignRecipient.query.filter_by(campaign_id=campaign_id, whatsapp_status='Sent').count(), 4)

    def test_memory_pressure_defers_claims_and_preserves_the_saved_send_position(self):
        campaign_id, policy_ids = self.seed()
        self.queue(campaign_id, policy_ids[:3])
        pressure = [(430 * 1024**2, 512 * 1024**2)]
        attempted = []

        def send(campaign, recipient, channel, **kwargs):
            attempted.append(recipient.lapsed_policy_id)
            if len(attempted) == 1:
                pressure[0] = (440 * 1024**2, 512 * 1024**2)
            return True, None

        with (
            patch('app.services.whatsapp_campaign_engine.memory_pressure', side_effect=lambda: pressure[0]),
            patch('app.routes.communications._refresh_template_status', return_value=SimpleNamespace(ok=True)),
            patch('app.routes.communications._send_to_recipient', side_effect=send),
        ):
            self.assertEqual(process_scheduled_campaigns()['processed'], 0)
            campaign = db.session.get(CommunicationCampaign, campaign_id)
            self.assertEqual(campaign.queue_status, 'queued')
            self.assertIsNone(campaign.send_batch_cursor_id)
            self.assertEqual(attempted, [])

            pressure[0] = None
            process_scheduled_campaigns()
            self.assertEqual(attempted, policy_ids[:1])
            self.assertEqual(campaign.queue_status, 'queued')
            checkpoint = campaign.send_batch_cursor_id
            self.assertIsNotNone(checkpoint)

            process_scheduled_campaigns()
            self.assertEqual(campaign.send_batch_cursor_id, checkpoint)
            self.assertEqual(attempted, policy_ids[:1])
            pressure[0] = None
            process_scheduled_campaigns()
            self.assertEqual(attempted, policy_ids[:3])
            self.assertEqual(campaign.queue_status, 'completed')

    def test_memory_probe_honors_container_and_parent_limits(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from app.services.worker_memory import _cgroup_memory_files, memory_pressure

        with TemporaryDirectory() as folder:
            root = Path(folder)
            leaf = root / 'service' / 'worker'
            leaf.mkdir(parents=True)
            membership = root / 'membership'
            membership.write_text('0::/service/worker\n4:memory:/legacy\n', encoding='ascii')
            (leaf / 'memory.current').write_text('99', encoding='ascii')
            (leaf / 'memory.max').write_text('max', encoding='ascii')
            (leaf.parent / 'memory.current').write_text('79', encoding='ascii')
            (leaf.parent / 'memory.max').write_text('100', encoding='ascii')
            files = _cgroup_memory_files(root, membership)
            self.assertIsNone(memory_pressure(files))
            (leaf.parent / 'memory.current').write_text('80', encoding='ascii')
            self.assertEqual(memory_pressure(files), (80, 100))
            legacy = root / 'memory' / 'legacy'
            legacy.mkdir(parents=True)
            (legacy / 'memory.usage_in_bytes').write_text('170', encoding='ascii')
            (legacy / 'memory.limit_in_bytes').write_text('200', encoding='ascii')
            self.assertEqual(memory_pressure(files), (170, 200))

    def test_five_is_exact_even_with_twenty_saved_recipients(self): self.assert_batch(5)

    def test_ten_is_exact_even_with_twenty_saved_recipients(self): self.assert_batch(10)

    def test_whole_list_is_available_and_can_be_queued(self):
        cid,ids=self.seed()
        extra=[LapsedPolicy(initials='Whole',surname=str(i),branch='A',cell_number='083'+str(i).zfill(7)) for i in range(501)]
        db.session.add_all(extra);db.session.commit()
        page=self.client.get(f'/communications/{cid}').data
        picker=page.split(b'data-client-results>')[1].split(b'</tbody>')[0]
        # The fixture also has two contacts without a phone (disabled rows).
        self.assertEqual(picker.count(b'name="policy_ids"'),523)
        self.queue(cid,ids+[p.id for p in extra])
        self.assertEqual(len(json.loads(db.session.get(CommunicationCampaign,cid).send_recipient_ids_json)),521)

    def test_schedule_freezes_selection_and_sast_without_sending_early(self):
        cid,ids=self.seed()
        self.queue(cid,ids[:5],selection_action='schedule',scheduled_at='2030-10-31T08:00')
        c=db.session.get(CommunicationCampaign,cid)
        self.assertEqual(c.scheduled_at,datetime(2030,10,31,6))
        first=c.send_recipient_ids_json
        self.queue(cid,ids[5:15])
        c=db.session.get(CommunicationCampaign,cid)
        self.assertEqual(c.send_recipient_ids_json,first)
        with patch('app.routes.communications._send_to_recipient') as sender:
            process_scheduled_campaigns();sender.assert_not_called()

    def test_empty_or_foreign_selection_cannot_queue_saved_clients(self):
        cid,ids=self.seed()
        self.queue(cid,[])
        self.assertEqual(db.session.get(CommunicationCampaign,cid).queue_status,'idle')
        self.login('other')
        self.assertEqual(self.queue(cid,ids[:5]).status_code,403)

    def test_duplicate_phone_and_optout_are_not_sent_twice(self):
        from app.services.communication_service import record_opt_out
        cid,ids=self.seed()
        db.session.get(LapsedPolicy,ids[1]).cell_number='+27821000000'
        opted=CampaignRecipient.query.filter_by(campaign_id=cid,lapsed_policy_id=ids[2]).one()
        record_opt_out(opted,'whatsapp');db.session.commit()
        self.queue(cid,ids[:5])
        selected=json.loads(db.session.get(CommunicationCampaign,cid).send_recipient_ids_json)
        self.assertEqual(len(selected),3)
        policy_ids={r.lapsed_policy_id for r in CampaignRecipient.query.filter(CampaignRecipient.id.in_(selected))}
        self.assertNotIn(ids[2],policy_ids)

    def test_recipient_row_controls_queue_only_that_row(self):
        import re
        cid, ids = self.seed()
        page = self.client.get(f'/communications/{cid}').data.decode()
        forms = re.findall(r'<form[^>]*data-recipient-send-form.*?</form>', page, re.S)
        self.assertEqual(len(forms), 20)
        for form in forms:
            self.assertIn(f'action="/communications/{cid}/queue-selection"', form)
            row_ids = re.findall(r'name="policy_ids" value="(\d+)"', form)
            self.assertEqual(len(row_ids), 1)
            self.assertIn(int(row_ids[0]), ids)
            self.assertIn('>Send Now</button>', form)
            self.assertIn('>Schedule Date</button>', form)
            self.assertNotIn('data-batch-send-form', form)
        self.queue(cid, [ids[7]], selection_action='schedule', scheduled_at='2030-10-31T08:00')
        campaign = db.session.get(CommunicationCampaign, cid)
        chosen = CampaignRecipient.query.filter_by(campaign_id=cid, lapsed_policy_id=ids[7]).one()
        self.assertEqual(json.loads(campaign.send_recipient_ids_json), [chosen.id])
        self.assertEqual(campaign.scheduled_at, datetime(2030,10,31,6))
        queued_page = self.client.get(f'/communications/{cid}').data.decode()
        self.assertIn('Campaign queued', queued_page)
