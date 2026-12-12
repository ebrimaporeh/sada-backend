"""SEC-22: a member removed from an organization must stop receiving the
organization's donation/payout notifications and change-request data."""
from decimal import Decimal

from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from apps.donations.models import Donation
from apps.notifications.models import Notification
from apps.organizations.permissions import OrganizationPermission as P
from apps.payments.models import Payout
from apps.users.models import OrganizationChangeRequest
import services.organization_service as organization_service
import services.payment_service as payment_service
from services import donation_service
from tests.test_campaigns import make_campaign
from tests.test_organizations import make_member, make_org_and_owner
from tests.test_permissions import authed_client


def org_campaign(org, creator):
    return make_campaign(owner=creator, organization=org)


def make_donation(campaign):
    return Donation.objects.create(
        campaign=campaign, amount=Decimal('50.00'), provider='wave', phone='+220877000000',
        payment_reference=f'SD-22-{Donation.objects.count()}', gateway='modempay', status=Donation.Status.PAID,
    )


class DonationRecipientsTest(APITestCase):
    def setUp(self):
        self.owner, self.org = make_org_and_owner()
        self.creator, _ = make_member(self.org, permissions=[P.CREATE_CAMPAIGN.value])
        self.campaign = org_campaign(self.org, self.creator)
        self.donation = make_donation(self.campaign)

    def test_creator_still_a_member_and_owner_are_notified(self):
        self.assertCountEqual(donation_service._donation_recipients(self.donation), [self.owner, self.creator])

    def test_removed_creator_is_no_longer_notified(self):
        organization_service.remove_member(self.org, self.creator, self.creator)
        self.assertEqual(donation_service._donation_recipients(self.donation), [self.owner])

    def test_individual_campaign_owner_unchanged(self):
        solo = make_campaign()
        self.assertEqual(donation_service._donation_recipients(make_donation(solo)), [solo.owner])

    def test_goal_reached_notification_skips_removed_creator(self):
        organization_service.remove_member(self.org, self.creator, self.creator)
        self.campaign.goal = Decimal('50.00')
        self.campaign.raised = Decimal('50.00')
        self.campaign.save(update_fields=['goal', 'raised'])
        self.assertTrue(self.campaign.is_funded)
        donation_service._confirm_donation(Donation.objects.create(
            campaign=self.campaign, amount=Decimal('1.00'), provider='wave', phone='+220877000000',
            payment_reference='SD-22b', gateway='modempay', status=Donation.Status.PENDING,
        ))
        users = set(Notification.objects.filter(
            notification_type=Notification.Type.GOAL_REACHED).values_list('user_id', flat=True))
        self.assertEqual(users, {self.owner.id})


class PayoutRecipientsTest(APITestCase):
    def setUp(self):
        self.owner, self.org = make_org_and_owner()
        self.requester, _ = make_member(self.org, permissions=[P.WITHDRAW_FUNDS.value])
        self.campaign = org_campaign(self.org, self.requester)
        self.payout = Payout.objects.create(
            campaign=self.campaign, requested_by=self.requester, amount=Decimal('10.00'), provider='wave',
        )

    def test_current_member_requester_is_notified(self):
        self.assertEqual(payment_service.get_payout_update_recipients(self.payout), [self.requester])

    def test_removed_requester_is_replaced_by_current_withdraw_holders(self):
        organization_service.remove_member(self.org, self.requester, self.requester)
        recipients = payment_service.get_payout_update_recipients(self.payout)
        self.assertEqual(recipients, [self.owner])

    def test_individual_requester_unchanged(self):
        solo = make_campaign()
        payout = Payout.objects.create(campaign=solo, requested_by=solo.owner, amount=Decimal('10.00'), provider='wave')
        self.assertEqual(payment_service.get_payout_update_recipients(payout), [solo.owner])


class ChangeRequestVisibilityTest(APITestCase):
    def setUp(self):
        self.owner, self.org = make_org_and_owner()
        self.member, _ = make_member(self.org, permissions=[P.MANAGE_ORGANIZATION.value])
        OrganizationChangeRequest.objects.create(
            organization=self.org, submitted_by=self.member, field_name='phone_2',
            current_value='', proposed_value='877001234',
        )
        authed_client(self.client, self.member)
        self.url = reverse('organization-change-request-mine')

    def _count(self):
        res = self.client.get(self.url)
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        return len(res.data['data']['change_requests'])

    def test_current_member_sees_their_requests(self):
        self.assertEqual(self._count(), 1)

    def test_removed_member_sees_nothing(self):
        organization_service.remove_member(self.org, self.member, self.member)
        self.assertEqual(self._count(), 0)
