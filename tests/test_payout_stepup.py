"""Phase 4 of the security audit (SEC-05 part 2, SEC-10, SEC-26): every payout
needs a fresh emailed code and goes only to a trusted destination; payout
numbers are added slowly and loudly; a password change signs out every other
session; the Owner and everyone who can withdraw hear about each request."""
import re
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.core import mail
from django.core.cache import caches
from django.core.exceptions import PermissionDenied
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from django.core.exceptions import ValidationError as DjangoValidationError
from rest_framework.exceptions import ValidationError as DRFValidationError
from rest_framework.test import APIClient, APITestCase
from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken, OutstandingToken

from apps.audit.models import AuditLog
from apps.organizations.permissions import OrganizationPermission as P
from apps.payments.models import Payout, PayoutDestination
from apps.users.models import User
import services.payment_service as payment_service
from services import step_up_service
from tests.payout_helpers import (
    ORG_PAYOUT_PHONE, clear_shared_cache, issue_step_up_code, make_destination, payout_data,
)
from tests.test_organizations import make_member, make_org_and_owner
from tests.test_payments import make_campaign
from tests.test_payout_gates import mock_gateway, request_payout


# step-up raises Django's ValidationError, payment_service DRF's; both are 400s.
ValidationError = (DjangoValidationError, DRFValidationError)


def make_verified_user(email='payer@example.com'):
    return User.objects.create_user(email=email, password='StrongPass@123', is_verified=True, phone='+220877000111')


class StepUpTestCase(APITestCase):
    def setUp(self):
        clear_shared_cache()
        self.addCleanup(clear_shared_cache)


def sent_code():
    """The 6-digit code in the most recent email."""
    return re.search(r'\b(\d{6})\b', mail.outbox[-1].body).group(1)


class StepUpEndpointTest(StepUpTestCase):
    def setUp(self):
        super().setUp()
        self.user = make_verified_user()
        self.client.force_authenticate(self.user)
        self.url = reverse('auth-step-up')
        mail.outbox = []

    def test_emails_a_six_digit_code_to_the_accounts_own_address(self):
        resp = self.client.post(self.url, {'purpose': 'payout'}, format='json')
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertEqual(resp.data['data']['expires_in'], 600)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [self.user.email])
        self.assertRegex(sent_code(), r'^\d{6}$')

    def test_requires_a_signed_in_user_and_a_known_purpose(self):
        self.client.force_authenticate(None)
        self.assertEqual(self.client.post(self.url, {'purpose': 'payout'}).status_code, status.HTTP_401_UNAUTHORIZED)
        self.client.force_authenticate(self.user)
        self.assertEqual(self.client.post(self.url, {'purpose': 'wire_everything'}).status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(self.client.post(self.url, {}).status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(len(mail.outbox), 0)

    def test_the_code_is_stored_hashed_never_in_the_clear(self):
        self.client.post(self.url, {'purpose': 'payout'}, format='json')
        code = sent_code()
        stored = caches['shared'].get(f'stepup:payout:{self.user.pk}')
        self.assertIsNotNone(stored)
        self.assertNotIn(code, stored)
        self.assertEqual(len(stored), 64)

    def test_a_second_request_within_a_minute_is_refused(self):
        self.client.post(self.url, {'purpose': 'payout'}, format='json')
        resp = self.client.post(self.url, {'purpose': 'payout'}, format='json')
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(len(mail.outbox), 1)

    def test_a_new_code_replaces_the_old_one(self):
        old = issue_step_up_code(self.user)
        new = issue_step_up_code(self.user)
        scope = step_up_service.user_scope(self.user, 'payout')
        if old != new:
            with self.assertRaises(ValidationError):
                step_up_service.check_code(scope, old)
        step_up_service.check_code(scope, new)

    @override_settings(THROTTLE_BYPASS=False)
    def test_the_endpoint_is_throttled_per_user(self):
        codes = [self.client.post(self.url, {'purpose': 'payout'}, format='json').status_code for _ in range(11)]
        self.assertEqual(codes[-1], status.HTTP_429_TOO_MANY_REQUESTS)


class StepUpServiceTest(StepUpTestCase):
    def setUp(self):
        super().setUp()
        self.user = make_verified_user('svc@example.com')
        self.scope = step_up_service.user_scope(self.user, 'payout')

    def test_a_code_works_once(self):
        code = step_up_service.issue_code(self.scope)
        step_up_service.check_code(self.scope, code)
        with self.assertRaises(ValidationError):
            step_up_service.check_code(self.scope, code)

    def test_a_missing_or_blank_code_is_refused(self):
        step_up_service.issue_code(self.scope)
        for bad in (None, '', '   '):
            with self.assertRaises(ValidationError):
                step_up_service.check_code(self.scope, bad)

    def test_a_code_expires_after_ten_minutes(self):
        code = step_up_service.issue_code(self.scope)
        import time
        real = time.time()
        with patch('time.time', return_value=real + 601):
            with self.assertRaises(ValidationError):
                step_up_service.check_code(self.scope, code)

    def test_the_code_is_still_valid_just_before_it_expires(self):
        code = step_up_service.issue_code(self.scope)
        import time
        real = time.time()
        with patch('time.time', return_value=real + 590):
            step_up_service.check_code(self.scope, code)

    def test_five_wrong_guesses_lock_the_code_even_for_the_right_answer(self):
        code = step_up_service.issue_code(self.scope)
        wrong = '000000' if code != '000000' else '111111'
        for _ in range(5):
            with self.assertRaises(ValidationError):
                step_up_service.check_code(self.scope, wrong)
        with self.assertRaises(ValidationError):
            step_up_service.check_code(self.scope, code)

    def test_four_wrong_guesses_still_leave_the_right_code_working(self):
        code = step_up_service.issue_code(self.scope)
        wrong = '000000' if code != '000000' else '111111'
        for _ in range(4):
            with self.assertRaises(ValidationError):
                step_up_service.check_code(self.scope, wrong)
        step_up_service.check_code(self.scope, code)

    def test_a_code_for_one_purpose_or_user_does_not_work_for_another(self):
        code = step_up_service.issue_code(self.scope)
        other_purpose = step_up_service.user_scope(self.user, 'payout_destination')
        other_user = step_up_service.user_scope(make_verified_user('other-svc@example.com'), 'payout')
        for scope in (other_purpose, other_user):
            with self.assertRaises(ValidationError):
                step_up_service.check_code(scope, code)
        step_up_service.check_code(self.scope, code)

    def test_it_fails_closed_when_the_cache_is_unreachable(self):
        with patch.object(step_up_service, '_cache', side_effect=ConnectionError('redis down')):
            with self.assertRaises(step_up_service.StepUpUnavailable):
                step_up_service.issue_code(self.scope)
            with self.assertRaises(step_up_service.StepUpUnavailable):
                step_up_service.check_code(self.scope, '123456')


class PayoutRequiresStepUpTest(StepUpTestCase):
    def setUp(self):
        super().setUp()
        self.disburse = mock_gateway(self)
        self.owner = make_verified_user('stepup-owner@example.com')
        self.campaign = make_campaign(owner=self.owner, raised=Decimal('500.00'))
        self.destination = make_destination(self.owner)

    def attempt(self, **overrides):
        data = {'campaign_id': self.campaign.id, 'amount': Decimal('100.00'), 'destination_id': self.destination.id, **overrides}
        return payment_service.request_payout(self.owner, data)

    def assertNoMoneyMoved(self):
        self.disburse.assert_not_called()
        self.assertEqual(Payout.objects.count(), 0)

    def test_refused_with_no_code(self):
        with self.assertRaises(ValidationError):
            self.attempt()
        with self.assertRaises(ValidationError):
            self.attempt(step_up_code='')
        self.assertNoMoneyMoved()

    def test_refused_with_a_wrong_code(self):
        issue_step_up_code(self.owner)
        with self.assertRaises(ValidationError):
            self.attempt(step_up_code='000000' if issue_step_up_code(self.owner) != '000000' else '111111')
        self.assertNoMoneyMoved()

    def test_refused_with_an_expired_code(self):
        code = issue_step_up_code(self.owner)
        import time
        real = time.time()
        with patch('time.time', return_value=real + 700):
            with self.assertRaises(ValidationError):
                self.attempt(step_up_code=code)
        self.assertNoMoneyMoved()

    def test_a_code_for_a_different_purpose_does_not_authorise_a_payout(self):
        code = issue_step_up_code(self.owner, 'payout_destination')
        with self.assertRaises(ValidationError):
            self.attempt(step_up_code=code)
        self.assertNoMoneyMoved()

    def test_refused_when_the_code_belongs_to_someone_else(self):
        code = issue_step_up_code(make_verified_user('someone-else@example.com'))
        with self.assertRaises(ValidationError):
            self.attempt(step_up_code=code)
        self.assertNoMoneyMoved()

    def test_a_correct_code_pays_out_once_and_cannot_be_reused(self):
        code = issue_step_up_code(self.owner)
        payout = self.attempt(step_up_code=code)
        self.assertEqual(payout.status, Payout.Status.COMPLETED)
        with self.assertRaises(ValidationError):
            self.attempt(step_up_code=code)
        self.assertEqual(Payout.objects.count(), 1)
        self.disburse.assert_called_once()

    def test_a_failed_earlier_check_does_not_burn_the_code(self):
        code = issue_step_up_code(self.owner)
        with self.assertRaises(ValidationError):
            self.attempt(step_up_code=code, amount=Decimal('9999.00'))  # over balance
        self.assertEqual(self.attempt(step_up_code=code).status, Payout.Status.COMPLETED)

    def test_it_fails_closed_if_the_code_store_is_down(self):
        code = issue_step_up_code(self.owner)
        with patch.object(step_up_service, '_cache', side_effect=ConnectionError('redis down')):
            with self.assertRaises(step_up_service.StepUpUnavailable):
                self.attempt(step_up_code=code)
        self.assertNoMoneyMoved()

    def test_over_http_a_missing_code_is_a_400_and_a_bad_gate_still_comes_first(self):
        self.client.force_authenticate(self.owner)
        body = {'campaign_id': str(self.campaign.id), 'amount': '100.00', 'destination_id': str(self.destination.id)}
        self.assertEqual(self.client.post(reverse('payout-request'), body, format='json').status_code, status.HTTP_400_BAD_REQUEST)
        body['step_up_code'] = issue_step_up_code(self.owner)
        resp = self.client.post(reverse('payout-request'), body, format='json')
        self.assertEqual(resp.status_code, status.HTTP_201_CREATED)


class IndividualDestinationBindingTest(StepUpTestCase):
    def setUp(self):
        super().setUp()
        self.disburse = mock_gateway(self)
        self.owner = make_verified_user('bind-owner@example.com')
        self.campaign = make_campaign(owner=self.owner, raised=Decimal('500.00'))

    def attempt(self, **overrides):
        data = {'campaign_id': self.campaign.id, 'amount': Decimal('100.00'), **overrides}
        if 'step_up_code' not in data:
            data['step_up_code'] = issue_step_up_code(self.owner)
        return payment_service.request_payout(self.owner, data)

    def test_refused_to_a_number_typed_into_the_request(self):
        with self.assertRaises(ValidationError):
            self.attempt(phone='+220877999999', provider='wave')
        self.disburse.assert_not_called()

    def test_a_typed_number_is_ignored_even_alongside_a_valid_destination(self):
        destination = make_destination(self.owner, phone='+220877000000')
        payout = self.attempt(destination_id=destination.id, phone='+220899999999')
        self.assertEqual(payout.phone, '+220877000000')

    def test_refused_to_an_unregistered_destination_id(self):
        import uuid
        with self.assertRaises(ValidationError):
            self.attempt(destination_id=uuid.uuid4())
        self.disburse.assert_not_called()

    def test_refused_to_someone_elses_destination(self):
        other = make_destination(make_verified_user('not-mine@example.com'), phone='+220877111222')
        with self.assertRaises(ValidationError):
            self.attempt(destination_id=other.id)
        self.disburse.assert_not_called()

    def test_refused_to_a_destination_still_in_cooling_off(self):
        destination = make_destination(self.owner, usable_in=timedelta(hours=47))
        with self.assertRaises(ValidationError) as ctx:
            self.attempt(destination_id=destination.id)
        self.assertIn('48-hour', str(ctx.exception))
        self.disburse.assert_not_called()

    def test_allowed_once_the_cooling_off_has_passed(self):
        destination = make_destination(self.owner, usable_in=timedelta(hours=47))
        PayoutDestination.objects.filter(pk=destination.pk).update(usable_from=timezone.now() - timedelta(seconds=1))
        self.assertEqual(self.attempt(destination_id=destination.id).phone, destination.phone)

    def test_refused_to_a_destination_whose_sms_confirmation_is_missing(self):
        destination = make_destination(self.owner, status=PayoutDestination.Status.PENDING, usable_in=timedelta(hours=-1))
        with self.assertRaises(ValidationError):
            self.attempt(destination_id=destination.id)
        self.disburse.assert_not_called()

    def test_refused_to_a_removed_destination(self):
        destination = make_destination(self.owner, status=PayoutDestination.Status.REMOVED)
        with self.assertRaises(ValidationError):
            self.attempt(destination_id=destination.id)

    def test_the_payout_uses_the_destinations_provider_and_number(self):
        destination = make_destination(self.owner, provider='afrimoney', phone='+220877123456')
        payout = self.attempt(destination_id=destination.id, provider='wave')
        self.assertEqual((payout.provider, payout.phone), ('afrimoney', '+220877123456'))
        self.assertEqual(self.disburse.call_args.kwargs['phone'], '+220877123456')

    def test_a_refused_destination_does_not_consume_the_step_up_code(self):
        code = issue_step_up_code(self.owner)
        with self.assertRaises(ValidationError):
            self.attempt(step_up_code=code, destination_id=None)
        destination = make_destination(self.owner)
        self.assertEqual(self.attempt(step_up_code=code, destination_id=destination.id).status, Payout.Status.COMPLETED)


class OrganizationDestinationBindingTest(StepUpTestCase):
    def setUp(self):
        super().setUp()
        self.disburse = mock_gateway(self)
        self.owner, self.org = make_org_and_owner()
        self.org.is_verified = True
        self.org.phone, self.org.phone_2 = '877000000', '877000001'
        self.org.save()
        self.campaign = make_campaign(owner=self.owner, organization=self.org, raised=Decimal('500.00'))
        self.treasurer, _ = make_member(self.org, permissions=[P.WITHDRAW_FUNDS.value])

    def attempt(self, user=None, **overrides):
        user = user or self.treasurer
        data = {'campaign_id': self.campaign.id, 'amount': Decimal('100.00'), 'provider': 'wave', **overrides}
        if 'step_up_code' not in data:
            data['step_up_code'] = issue_step_up_code(user)
        return payment_service.request_payout(user, data)

    def test_accepts_either_of_the_organizations_numbers_in_any_format(self):
        for phone in ('+220877000000', '877000000', '+220 877 000 001'):
            self.assertEqual(self.attempt(phone=phone).status, Payout.Status.COMPLETED, phone)

    def test_refuses_any_other_number(self):
        for phone in ('+220877999999', '', None):
            with self.assertRaises(ValidationError, msg=repr(phone)):
                self.attempt(phone=phone)
        self.disburse.assert_not_called()

    def test_a_personal_saved_destination_does_not_unlock_an_org_payout(self):
        destination = make_destination(self.treasurer, phone='+220877999999')
        with self.assertRaises(ValidationError):
            self.attempt(phone='+220877999999', destination_id=destination.id)
        self.disburse.assert_not_called()

    def test_an_org_without_any_phone_cannot_pay_out(self):
        self.org.phone = self.org.phone_2 = ''
        self.org.save()
        with self.assertRaises(ValidationError):
            self.attempt(phone='+220877000000')

    def test_org_payouts_also_need_a_step_up_code(self):
        with self.assertRaises(ValidationError):
            payment_service.request_payout(self.treasurer, {
                'campaign_id': self.campaign.id, 'amount': Decimal('100.00'), 'provider': 'wave', 'phone': '+220877000000',
            })
        self.disburse.assert_not_called()

    def test_the_view_accepts_an_org_number_with_a_code(self):
        self.client.force_authenticate(self.treasurer)
        resp = self.client.post(reverse('payout-request'), {
            'campaign_id': str(self.campaign.id), 'amount': '100.00', 'provider': 'wave',
            'phone': '+220877000001', 'step_up_code': issue_step_up_code(self.treasurer),
        }, format='json')
        self.assertEqual(resp.status_code, status.HTTP_201_CREATED)


@patch('sms.tasks.send_payout_destination_added_sms_task.delay')
@patch('emails.tasks.send_payout_destination_added_email_task.delay')
@patch('sms.tasks.send_payout_destination_code_sms_task.delay')
class AddPayoutDestinationTest(StepUpTestCase):
    def setUp(self):
        super().setUp()
        self.user = make_verified_user('adder@example.com')
        self.client.force_authenticate(self.user)
        self.url = reverse('payout-destination-list')

    def add(self, phone='877222333', provider='wave', code=True):
        body = {'provider': provider, 'phone': phone}
        if code is True:
            body['step_up_code'] = issue_step_up_code(self.user, 'payout_destination')
        elif code:
            body['step_up_code'] = code
        return self.client.post(self.url, body, format='json')

    def test_needs_a_step_up_code(self, *_):
        for code in (False, '123456'):
            self.assertEqual(self.add(code=code).status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(PayoutDestination.objects.count(), 0)

    def test_a_payout_code_does_not_authorise_adding_a_number(self, *_):
        resp = self.add(code=issue_step_up_code(self.user, 'payout'))
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(PayoutDestination.objects.count(), 0)

    def test_adds_a_pending_destination_with_a_48_hour_wait(self, mock_code_sms, mock_email, mock_sms):
        resp = self.add()
        self.assertEqual(resp.status_code, status.HTTP_201_CREATED)
        destination = PayoutDestination.objects.get()
        self.assertEqual((destination.phone, destination.provider, destination.status), ('+220877222333', 'wave', 'pending'))
        wait = destination.usable_from - timezone.now()
        self.assertGreater(wait, timedelta(hours=47, minutes=59))
        self.assertLess(wait, timedelta(hours=48, minutes=1))
        self.assertFalse(resp.data['data']['destination']['can_use'])

    def test_texts_a_code_to_the_new_number_and_warns_the_account_by_email_and_sms(self, mock_code_sms, mock_email, mock_sms):
        self.add()
        destination = PayoutDestination.objects.get()
        mock_code_sms.assert_called_once()
        self.assertEqual(mock_code_sms.call_args.args[0], str(destination.pk))
        self.assertRegex(mock_code_sms.call_args.args[1], r'^\d{6}$')
        mock_email.assert_called_once_with(str(destination.pk))
        mock_sms.assert_called_once_with(str(destination.pk))

    def test_the_notice_email_goes_to_the_account_not_the_new_number(self, *_):
        self.add()
        from emails.service import email_service
        mail.outbox = []
        self.assertTrue(email_service.send_payout_destination_added_email(PayoutDestination.objects.get()))
        self.assertEqual(mail.outbox[0].to, [self.user.email])
        self.assertIn('48-hour', mail.outbox[0].body)
        self.assertNotIn('877222333', mail.outbox[0].body)

    def test_is_audited(self, *_):
        self.add()
        self.assertTrue(AuditLog.objects.filter(action=AuditLog.Action.PAYOUT_DESTINATION_ADDED, actor=self.user).exists())

    def test_rejects_bad_numbers_unsupported_networks_duplicates_and_a_sixth_number(self, *_):
        self.assertEqual(self.add(phone='12345').status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(self.add(provider='aps').status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(self.add().status_code, status.HTTP_201_CREATED)
        self.assertEqual(self.add().status_code, status.HTTP_400_BAD_REQUEST)
        for n in range(4):
            self.assertEqual(self.add(phone=f'87700000{n}').status_code, status.HTTP_201_CREATED)
        self.assertEqual(self.add(phone='877999999').status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(PayoutDestination.objects.count(), 5)

    def test_the_list_shows_only_my_live_destinations(self, *_):
        self.add()
        make_destination(make_verified_user('other-list@example.com'), phone='+220877555666')
        removed = make_destination(self.user, phone='+220877444555', status=PayoutDestination.Status.REMOVED)
        data = self.client.get(self.url).data['data']['destinations']
        self.assertEqual([d['phone'] for d in data], ['+220877222333'])
        self.assertNotIn(str(removed.pk), str(data))

    def test_requires_authentication(self, *_):
        self.client.force_authenticate(None)
        self.assertEqual(self.client.get(self.url).status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(self.client.post(self.url, {}).status_code, status.HTTP_401_UNAUTHORIZED)


@patch('sms.tasks.send_payout_destination_added_sms_task.delay')
@patch('emails.tasks.send_payout_destination_added_email_task.delay')
class ConfirmPayoutDestinationTest(StepUpTestCase):
    def setUp(self):
        super().setUp()
        self.user = make_verified_user('confirmer@example.com')
        self.client.force_authenticate(self.user)
        with patch('sms.tasks.send_payout_destination_code_sms_task.delay') as sms, \
                patch('sms.tasks.send_payout_destination_added_sms_task.delay'), \
                patch('emails.tasks.send_payout_destination_added_email_task.delay'):
            self.client.post(reverse('payout-destination-list'), {
                'provider': 'wave', 'phone': '877222333',
                'step_up_code': issue_step_up_code(self.user, 'payout_destination'),
            }, format='json')
        self.destination = PayoutDestination.objects.get()
        self.sms_code = sms.call_args.args[1]
        self.url = reverse('payout-destination-confirm', args=[self.destination.pk])

    def test_the_sms_code_confirms_the_number(self, *_):
        resp = self.client.post(self.url, {'code': self.sms_code}, format='json')
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.destination.refresh_from_db()
        self.assertEqual(self.destination.status, PayoutDestination.Status.ACTIVE)
        self.assertIsNotNone(self.destination.confirmed_at)
        self.assertTrue(AuditLog.objects.filter(action=AuditLog.Action.PAYOUT_DESTINATION_CONFIRMED).exists())

    def test_confirming_does_not_shorten_the_waiting_period(self, *_):
        before = self.destination.usable_from
        self.client.post(self.url, {'code': self.sms_code}, format='json')
        self.destination.refresh_from_db()
        self.assertEqual(self.destination.usable_from, before)
        self.assertFalse(self.destination.is_usable())

    def test_a_wrong_code_does_not_confirm_and_five_wrong_codes_lock_it(self, *_):
        wrong = '000000' if self.sms_code != '000000' else '111111'
        for _n in range(5):
            self.assertEqual(self.client.post(self.url, {'code': wrong}, format='json').status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(self.client.post(self.url, {'code': self.sms_code}, format='json').status_code, status.HTTP_400_BAD_REQUEST)
        self.destination.refresh_from_db()
        self.assertEqual(self.destination.status, PayoutDestination.Status.PENDING)

    def test_the_sms_code_is_single_use_and_already_confirmed_is_a_400(self, *_):
        self.client.post(self.url, {'code': self.sms_code}, format='json')
        self.assertEqual(self.client.post(self.url, {'code': self.sms_code}, format='json').status_code, status.HTTP_400_BAD_REQUEST)

    def test_someone_else_cannot_confirm_resend_or_remove_my_number(self, *_):
        self.client.force_authenticate(make_verified_user('intruder@example.com'))
        self.assertEqual(self.client.post(self.url, {'code': self.sms_code}, format='json').status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(self.client.post(reverse('payout-destination-resend', args=[self.destination.pk])).status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(self.client.delete(reverse('payout-destination-detail', args=[self.destination.pk])).status_code, status.HTTP_404_NOT_FOUND)
        self.destination.refresh_from_db()
        self.assertEqual(self.destination.status, PayoutDestination.Status.PENDING)

    def test_resend_texts_a_new_code_once_a_minute(self, *_):
        with patch('sms.tasks.send_payout_destination_code_sms_task.delay') as sms:
            url = reverse('payout-destination-resend', args=[self.destination.pk])
            first = self.client.post(url)
            second = self.client.post(url)
        self.assertEqual(first.status_code, status.HTTP_200_OK)
        self.assertEqual(second.status_code, status.HTTP_400_BAD_REQUEST)
        sms.assert_called_once()

    def test_remove_marks_it_removed_and_audits_it(self, *_):
        resp = self.client.delete(reverse('payout-destination-detail', args=[self.destination.pk]))
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.destination.refresh_from_db()
        self.assertEqual(self.destination.status, PayoutDestination.Status.REMOVED)
        self.assertTrue(AuditLog.objects.filter(action=AuditLog.Action.PAYOUT_DESTINATION_REMOVED).exists())

    def test_a_removed_number_can_be_added_again(self, *_):
        self.client.delete(reverse('payout-destination-detail', args=[self.destination.pk]))
        with patch('sms.tasks.send_payout_destination_code_sms_task.delay'), patch('sms.tasks.send_payout_destination_added_sms_task.delay'):
            resp = self.client.post(reverse('payout-destination-list'), {
                'provider': 'wave', 'phone': '877222333',
                'step_up_code': issue_step_up_code(self.user, 'payout_destination'),
            }, format='json')
        self.assertEqual(resp.status_code, status.HTTP_201_CREATED)

    def test_an_added_number_cannot_be_paid_before_it_is_usable_even_with_a_step_up_code(self, *_):
        self.client.post(self.url, {'code': self.sms_code}, format='json')
        mock_gateway(self)
        campaign = make_campaign(owner=self.user, raised=Decimal('500.00'))
        with self.assertRaises(ValidationError):
            request_payout(self.user, campaign, destination_id=self.destination.id)


class PayoutRequestNoticeTest(StepUpTestCase):
    """SEC-26."""

    def setUp(self):
        super().setUp()
        self.disburse = mock_gateway(self)
        self.owner, self.org = make_org_and_owner()
        self.org.is_verified = True
        self.org.phone = '877000000'
        self.org.save()
        self.campaign = make_campaign(owner=self.owner, organization=self.org, raised=Decimal('500.00'))
        self.treasurer, _ = make_member(self.org, permissions=[P.WITHDRAW_FUNDS.value])
        self.second_treasurer, _ = make_member(self.org, permissions=[P.WITHDRAW_FUNDS.value, P.EDIT_CAMPAIGN.value])
        self.plain_member, _ = make_member(self.org, permissions=[P.CREATE_CAMPAIGN.value])

    def test_recipients_are_the_owner_and_every_withdraw_funds_holder(self):
        recipients = {u.pk for u in payment_service.get_payout_notice_recipients(self.campaign)}
        self.assertEqual(recipients, {self.owner.pk, self.treasurer.pk, self.second_treasurer.pk})

    def test_each_request_emails_all_of_them_and_nobody_else(self):
        mail.outbox = []
        with self.captureOnCommitCallbacks(execute=True):
            request_payout(self.treasurer, self.campaign)
        notices = [m for m in mail.outbox if 'requested from' in m.subject]
        self.assertEqual({addr for m in notices for addr in m.to},
                         {self.owner.email, self.treasurer.email, self.second_treasurer.email})
        self.assertNotIn(self.plain_member.email, {addr for m in mail.outbox for addr in m.to})
        body = notices[0].body
        self.assertIn('D100', body)

    def test_the_notice_names_who_asked_and_masks_the_number(self):
        mail.outbox = []
        with self.captureOnCommitCallbacks(execute=True):
            request_payout(self.treasurer, self.campaign)
        owner_notice = next(m for m in mail.outbox if m.to == [self.owner.email] and 'requested from' in m.subject)
        self.assertIn(self.treasurer.full_name or self.treasurer.email, owner_notice.body)
        self.assertNotIn('877000000', owner_notice.body)

    def test_an_individual_owner_is_alerted_to_their_own_payout_request(self):
        owner = make_verified_user('self-alert@example.com')
        campaign = make_campaign(owner=owner, raised=Decimal('500.00'))
        mail.outbox = []
        with self.captureOnCommitCallbacks(execute=True):
            request_payout(owner, campaign)
        self.assertTrue(any(m.to == [owner.email] and 'requested from' in m.subject for m in mail.outbox))

    @patch('sms.service.SmsService.send_payout_requested_notice_sms')
    def test_each_recipient_is_also_texted(self, mock_sms):
        with self.captureOnCommitCallbacks(execute=True):
            request_payout(self.treasurer, self.campaign)
        self.assertEqual({c.args[0].pk for c in mock_sms.call_args_list},
                         {self.owner.pk, self.treasurer.pk, self.second_treasurer.pk})

    def test_a_refused_payout_sends_no_notice(self):
        mail.outbox = []
        with self.assertRaises(ValidationError):
            payment_service.request_payout(self.treasurer, {
                'campaign_id': self.campaign.id, 'amount': Decimal('100.00'), 'provider': 'wave', 'phone': '+220877000000',
            })
        self.assertEqual([m for m in mail.outbox if 'requested from' in m.subject], [])

    def test_one_failing_recipient_does_not_suppress_the_others(self):
        from emails.service import email_service
        real = email_service.send_payout_requested_notice_email
        calls = []

        def flaky(recipient, payout):
            calls.append(recipient.pk)
            if recipient.pk == self.owner.pk:
                return False
            return real(recipient, payout)

        mail.outbox = []
        with patch.object(email_service, 'send_payout_requested_notice_email', side_effect=flaky):
            from emails.tasks import send_payout_requested_notice_task
            payout = request_payout(self.treasurer, self.campaign)
            calls.clear()
            try:
                send_payout_requested_notice_task.apply(args=[str(payout.id)])
            except Exception:
                pass
        self.assertEqual(set(calls), {self.owner.pk, self.treasurer.pk, self.second_treasurer.pk})


class TokenRevocationTest(APITestCase):
    """SEC-10."""

    def setUp(self):
        self.user = User.objects.create_user(
            email='revoke@example.com', password='StrongPass@123', email_verified=True,
        )
        self.password = 'StrongPass@123'

    def login(self):
        client = APIClient()
        resp = client.post(reverse('auth-login'), {'email': self.user.email, 'password': self.password}, format='json')
        self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.data)
        return client, resp.data['data']['tokens']

    def refresh(self, token):
        return APIClient().post(reverse('auth-token-refresh'), {'refresh': token}, format='json').status_code

    def test_changing_the_password_kills_every_other_sessions_refresh_token(self):
        client_a, tokens_a = self.login()
        _client_b, tokens_b = self.login()
        client_a.credentials(HTTP_AUTHORIZATION=f'Bearer {tokens_a["access"]}')
        resp = client_a.post(reverse('auth-change-password'), {
            'old_password': self.password, 'new_password': 'NewStrongPass@456', 'new_password_confirm': 'NewStrongPass@456',
        }, format='json')
        self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.data)
        self.assertEqual(self.refresh(tokens_a['refresh']), status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(self.refresh(tokens_b['refresh']), status.HTTP_401_UNAUTHORIZED)

    def test_the_caller_gets_a_fresh_pair_that_keeps_their_session_alive(self):
        client, tokens = self.login()
        client.credentials(HTTP_AUTHORIZATION=f'Bearer {tokens["access"]}')
        resp = client.post(reverse('auth-change-password'), {
            'old_password': self.password, 'new_password': 'NewStrongPass@456', 'new_password_confirm': 'NewStrongPass@456',
        }, format='json')
        fresh = resp.data['data']['tokens']
        self.assertEqual(self.refresh(fresh['refresh']), status.HTTP_200_OK)

    def test_a_rotated_refresh_token_is_also_killed(self):
        # SimpleJWT 5.5.0 records the rotated token in OutstandingToken, so
        # blacklist-all on a password change must cover it, not just the
        # token issued at login.
        client, tokens = self.login()
        rotated = APIClient().post(reverse('auth-token-refresh'), {'refresh': tokens['refresh']}, format='json')
        self.assertEqual(rotated.status_code, status.HTTP_200_OK)
        rotated_refresh = rotated.data['refresh']
        self.assertNotEqual(rotated_refresh, tokens['refresh'])
        self.assertEqual(OutstandingToken.objects.filter(user=self.user).count(), 2)
        client.credentials(HTTP_AUTHORIZATION=f'Bearer {rotated.data["access"]}')
        resp = client.post(reverse('auth-change-password'), {
            'old_password': self.password, 'new_password': 'NewStrongPass@456', 'new_password_confirm': 'NewStrongPass@456',
        }, format='json')
        self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.data)
        self.assertEqual(self.refresh(rotated_refresh), status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(self.refresh(tokens['refresh']), status.HTTP_401_UNAUTHORIZED)

    def test_setting_a_first_password_revokes_other_sessions_too(self):
        self.user.set_unusable_password()
        self.user.save()
        _client, tokens = self.login_unusable()
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f'Bearer {tokens["access"]}')
        resp = client.post(reverse('auth-set-password'), {
            'new_password': 'NewStrongPass@456', 'new_password_confirm': 'NewStrongPass@456',
        }, format='json')
        self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.data)
        self.assertEqual(self.refresh(tokens['refresh']), status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(self.refresh(resp.data['data']['tokens']['refresh']), status.HTTP_200_OK)

    def login_unusable(self):
        from rest_framework_simplejwt.tokens import RefreshToken
        refresh = RefreshToken.for_user(self.user)
        return None, {'access': str(refresh.access_token), 'refresh': str(refresh)}

    def test_resetting_the_password_revokes_every_outstanding_refresh_token(self):
        _c, tokens = self.login()
        from django_rest_passwordreset.models import ResetPasswordToken
        reset = ResetPasswordToken.objects.create(user=self.user)
        resp = APIClient().post('/api/v1/auth/password-reset/confirm/', {
            'token': reset.key, 'password': 'ResetStrongPass@789',
        }, format='json')
        self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.data)
        self.assertEqual(self.refresh(tokens['refresh']), status.HTTP_401_UNAUTHORIZED)

    def test_revoking_is_scoped_to_the_one_user_and_is_idempotent(self):
        from services.auth_service import revoke_all_refresh_tokens
        other = User.objects.create_user(email='bystander@example.com', password='x', email_verified=True)
        from rest_framework_simplejwt.tokens import RefreshToken
        RefreshToken.for_user(other)
        RefreshToken.for_user(self.user)
        revoke_all_refresh_tokens(self.user)
        revoke_all_refresh_tokens(self.user)
        self.assertFalse(OutstandingToken.objects.filter(user=self.user, blacklistedtoken__isnull=True).exists())
        self.assertTrue(OutstandingToken.objects.filter(user=other, blacklistedtoken__isnull=True).exists())
        self.assertEqual(BlacklistedToken.objects.filter(token__user=self.user).count(), 1)

    def test_a_wrong_old_password_revokes_nothing(self):
        client, tokens = self.login()
        client.credentials(HTTP_AUTHORIZATION=f'Bearer {tokens["access"]}')
        client.post(reverse('auth-change-password'), {
            'old_password': 'nope', 'new_password': 'NewStrongPass@456', 'new_password_confirm': 'NewStrongPass@456',
        }, format='json')
        self.assertEqual(self.refresh(tokens['refresh']), status.HTTP_200_OK)


class PayoutTargetInEligibilityTest(StepUpTestCase):
    def test_individual_campaign_reports_saved_destinations_as_the_target(self):
        owner = make_verified_user('target-ind@example.com')
        campaign = make_campaign(owner=owner, raised=Decimal('100.00'))
        self.client.force_authenticate(owner)
        data = self.client.get(reverse('payout-eligibility', args=[campaign.id])).data['data']
        self.assertEqual(data['payout_target'], {'type': 'individual', 'phones': []})

    def test_organization_campaign_lists_only_the_organizations_numbers(self):
        owner, org = make_org_and_owner()
        org.phone, org.phone_2 = '877000000', ''
        org.save()
        campaign = make_campaign(owner=owner, organization=org, raised=Decimal('100.00'))
        self.client.force_authenticate(owner)
        data = self.client.get(reverse('payout-eligibility', args=[campaign.id])).data['data']
        self.assertEqual(data['payout_target'], {'type': 'organization', 'phones': ['+220877000000']})


class GrandfatherMigrationTest(StepUpTestCase):
    """0011: existing default_payment_phone values become active destinations,
    but only clean ones -- never defaulting a blank provider to wave."""

    def run_migration(self):
        import importlib
        from django.apps import apps
        module = importlib.import_module('apps.payments.migrations.0011_grandfather_payout_destinations')
        module.grandfather_default_payment_phones(apps, None)

    def user(self, email, phone, provider, **kw):
        return User.objects.create_user(
            email=email, password='x', default_payment_phone=phone, default_payment_provider=provider, **kw,
        )

    def test_a_clean_row_becomes_an_active_immediately_usable_destination(self):
        user = self.user('clean@example.com', '+220833553898', 'wave')
        self.run_migration()
        destination = user.payout_destinations.get()
        self.assertEqual((destination.provider, destination.phone, destination.status), ('wave', '+220833553898', 'active'))
        self.assertIsNotNone(destination.confirmed_at)
        self.assertTrue(destination.is_usable())

    def test_a_bare_nine_digit_number_is_normalized(self):
        user = self.user('bare@example.com', '833553898', 'afrimoney')
        self.run_migration()
        self.assertEqual(user.payout_destinations.get().phone, '+220833553898')

    def test_a_blank_provider_is_skipped_not_defaulted_to_wave(self):
        user = self.user('blank@example.com', '+220833553899', '')
        self.run_migration()
        self.assertFalse(user.payout_destinations.exists())

    def test_unsupported_provider_bad_number_and_inactive_accounts_are_skipped(self):
        skipped = [
            self.user('aps@example.com', '+220833553801', 'aps'),
            self.user('badnum@example.com', '12345', 'wave'),
            self.user('inactive@example.com', '+220833553802', 'wave', is_active=False),
            self.user('nophone@example.com', '', 'wave'),
        ]
        self.run_migration()
        self.assertEqual(PayoutDestination.objects.count(), 0)
        self.assertTrue(all(not u.payout_destinations.exists() for u in skipped))

    def test_a_grandfathered_destination_can_actually_be_paid_to(self):
        owner = self.user('payable@example.com', '+220877000000', 'wave', is_verified=True)
        self.run_migration()
        mock_gateway(self)
        campaign = make_campaign(owner=owner, raised=Decimal('500.00'))
        payout = request_payout(owner, campaign)
        self.assertEqual(payout.phone, '+220877000000')

    def test_it_is_idempotent_and_leaves_an_existing_live_destination_alone(self):
        user = self.user('twice@example.com', '+220833553898', 'wave')
        self.run_migration()
        self.run_migration()
        self.assertEqual(user.payout_destinations.count(), 1)

    def test_a_removed_destination_does_not_block_regrandfathering_but_a_live_one_does(self):
        user = self.user('removed@example.com', '+220833553898', 'wave')
        make_destination(user, phone='+220833553898', status=PayoutDestination.Status.REMOVED)
        self.run_migration()
        self.assertEqual(user.payout_destinations.exclude(status='removed').count(), 1)
