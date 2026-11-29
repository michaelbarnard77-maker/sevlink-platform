import json
import uuid
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from . import test_suppliers as helpers
from .models import Subcontractor, SupplierActivity, AssignmentReview, TeamAppointment, JobInvoice
from .regions import eligible


@override_settings(**helpers.SETTINGS)
class SupplierRemovalTests(TestCase):
    setUpTestData = classmethod(helpers.SupplierTests.setUpTestData.__func__)
    setUp = helpers.SupplierTests.setUp
    create_team_assignment = helpers.SupplierTests.create_team_assignment
    profile_body = helpers.SupplierTests.profile_body

    def remove(self, version=1):
        return helpers.post(self.client, 'supplier_remove', {'version':version}, self.partner.pk)

    def test_removal_with_booking_invoice_payment_preserves_history_and_hides_choices(self):
        crew, allocation = self.create_team_assignment()
        start, end = helpers.slots()
        booking = TeamAppointment.objects.create(assignment=allocation,team=crew,starts_at=start,ends_at=end,actor=self.ops)
        invoice = self.client.post(reverse('maintenance_invoice',args=[self.job.pk]),dict(number='REMOVAL-HISTORY',amount='1000',due_date=str(timezone.localdate()),subcontractor=str(self.partner.pk),attachments=helpers.document()),HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()))
        self.assertEqual(invoice.status_code,201,invoice.content)
        invoice_id=invoice.json()['id']
        pay=self.client.post(reverse('maintenance_invoice_payment',args=[self.job.pk,invoice_id]),json.dumps(dict(version=1,amount='500',paid_on=str(timezone.localdate()),reference='Saved payment')),content_type='application/json',HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()))
        self.assertEqual(pay.status_code,201,pay.content)
        response=self.remove();self.assertEqual(response.status_code,200,response.content)
        self.partner.refresh_from_db();self.assertIsNotNone(self.partner.removed_at);self.assertFalse(self.partner.active)
        self.assertEqual(Subcontractor.objects.get(pk=self.partner.pk).name,self.partner.name)
        self.assertTrue(AssignmentReview.objects.filter(assignment=allocation,reason__contains='removed').exists())
        booking.refresh_from_db();self.assertIsNone(booking.cancelled_at)
        saved=JobInvoice.objects.get(pk=invoice_id);self.assertEqual(saved.paid_amount,500);self.assertEqual(saved.subcontractor_id,self.partner.pk)
        self.assertEqual(self.client.get(reverse('maintenance_invoice_pdf',args=[self.job.pk,invoice_id])).status_code,200)
        for status in ('','active','inactive','archived'):
            data=self.client.get(reverse('operations_regions'),{'status':status}).json()
            self.assertNotIn(str(self.partner.pk),[s['id'] for s in data['subcontractors']['results']])
        self.assertFalse(eligible(self.home).filter(pk=self.partner.pk).exists())
        data=self.client.get(reverse('operations_calendar'),{'week':str(start.date())}).json()
        self.assertNotIn(str(self.partner.pk),[s['id'] for s in data['suppliers']])
        self.assertNotIn(str(crew.pk),[s['id'] for s in data['all_teams']])
        self.assertTrue(any(a['id']==booking.pk for a in data['appointments']))
        self.assertEqual(self.client.get(reverse('supplier_profile',args=[self.partner.pk])).json()['name'],self.partner.name)
        self.assertEqual(self.remove().status_code,200)
        self.assertEqual(SupplierActivity.objects.filter(subcontractor=self.partner,action='Subcontractor removed').count(),1)

    def test_stale_version_permissions_and_reactivation_blocked(self):
        self.assertEqual(self.remove(0).status_code,409)
        for user in (self.pm,self.tenant):
            self.client.force_login(user);self.assertEqual(self.remove().status_code,403)
        self.client.force_login(self.ops);self.assertEqual(self.remove().status_code,200)
        body=self.profile_body(version=2,status='active')
        self.assertEqual(helpers.post(self.client,'supplier_profile',body,self.partner.pk).status_code,409)
        self.partner.refresh_from_db();self.assertFalse(self.partner.active)
        self.assertEqual(helpers.assign(self.client,self.cape_job,self.partner).status_code,400)
