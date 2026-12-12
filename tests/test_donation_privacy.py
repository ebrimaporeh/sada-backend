"""A donor's mobile-money number and payment reference must only ever be
returned to that donor (and to admins). Before this, one serializer fed the
unauthenticated public donor list, the unauthenticated verify endpoint and
both owner-side lists, so `GET /donations/campaign/<slug>/public/` returned
every donor's phone -- including donors who chose to be anonymous.
"""
from decimal import Decimal

from django.core.cache import cache
from django.test import override_settings
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from apps.campaigns.models import Campaign, Category
from apps.donations.models import Donation
from apps.organizations.models import OrganizationMembership, OrganizationRole, OrganizationType
from apps.organizations.permissions import OrganizationPermission
from apps.users.models import User
import services.organization_service as organization_service

PHONE = '+220877000111'
SENSITIVE_FIELDS = ('phone', 'payment_reference', 'provider', 'gateway', 'fee', 'net_amount')


def make_campaign(owner, **kwargs):
    category = Category.objects.create(name=f'Category {Category.objects.count()}')
    defaults = {
        'owner': owner,
        'category': category,
        'title': 'Well for Bakau',
        'slug': f'well-for-bakau-{Campaign.objects.count()}',
        'short_description': 'Clean water',
        'story': 'A well for the community.',
        'goal': Decimal('10000.00'),
        'status': Campaign.Status.ACTIVE,
    }
    defaults.update(kwargs)
    return Campaign.objects.create(**defaults)


def make_org_type():
    return OrganizationType.objects.create(
        slug=f'org-type-{OrganizationType.objects.count()}', name='Community Organization', is_visible=True,
    )


def make_donation(reference, **kwargs):
    defaults = {
        'amount': Decimal('50.00'), 'provider': 'wave', 'phone': PHONE,
        'gateway': 'modempay', 'status': Donation.Status.PAID,
        'payment_reference': reference,
    }
    defaults.update(kwargs)
    return Donation.objects.create(**defaults)


class PublicDonorListPrivacyTest(APITestCase):
    def setUp(self):
        owner = User.objects.create_user(email='owner@example.com', password='pass')
        self.campaign = make_campaign(owner)
        self.url = reverse('public-campaign-donors', kwargs={'slug': self.campaign.slug})

    def test_public_list_never_exposes_phone_or_payment_details(self):
        donor = User.objects.create_user(email='donor@example.com', password='pass', first_name='Awa', last_name='Jallow')
        make_donation('SD-PUB1', campaign=self.campaign, donor=donor, message='Allah yarhamu')

        response = self.client.get(self.url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        row = response.data['results'][0]
        for field in SENSITIVE_FIELDS:
            self.assertNotIn(field, row)
        self.assertNotIn(PHONE, response.content.decode())
        self.assertNotIn('SD-PUB1', response.content.decode())

    def test_public_list_keeps_the_fields_the_campaign_page_renders(self):
        donor = User.objects.create_user(email='donor@example.com', password='pass', first_name='Awa', last_name='Jallow')
        make_donation('SD-PUB2', campaign=self.campaign, donor=donor, message='Allah yarhamu')

        row = self.client.get(self.url).data['results'][0]

        self.assertEqual(set(row), {'id', 'donor_name', 'is_anonymous', 'amount', 'message', 'paid_at'})
        self.assertEqual(row['donor_name'], 'Awa Jallow')
        self.assertEqual(row['message'], 'Allah yarhamu')

    def test_anonymous_donation_exposes_neither_name_nor_phone(self):
        make_donation(
            'SD-PUB3', campaign=self.campaign, donor=None,
            donor_name='Fatou Secret', is_anonymous=True,
        )

        response = self.client.get(self.url)

        row = response.data['results'][0]
        self.assertEqual(row['donor_name'], 'Anonymous')
        self.assertTrue(row['is_anonymous'])
        body = response.content.decode()
        self.assertNotIn(PHONE, body)
        self.assertNotIn('Fatou Secret', body)

    def test_sort_still_works(self):
        make_donation('SD-PUB4', campaign=self.campaign, amount=Decimal('10.00'))
        make_donation('SD-PUB5', campaign=self.campaign, amount=Decimal('900.00'))

        response = self.client.get(self.url, {'sort': 'highest'})

        amounts = [Decimal(str(r['amount'])) for r in response.data['results']]
        self.assertEqual(amounts, [Decimal('900.00'), Decimal('10.00')])


class DonationVerifyPrivacyTest(APITestCase):
    def setUp(self):
        cache.clear()
        owner = User.objects.create_user(email='owner@example.com', password='pass')
        self.campaign = make_campaign(owner)

    def _verify(self, reference):
        return self.client.get(reverse('donation-verify', kwargs={'reference': reference}))

    def test_verify_returns_only_status_fields(self):
        make_donation('SD-VER1', campaign=self.campaign, source_url='https://example.org/give')

        response = self._verify('SD-VER1')

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        donation = response.data['data']['donation']
        self.assertEqual(
            set(donation),
            {'status', 'amount', 'currency', 'campaign_title', 'campaign_slug', 'source_url'},
        )
        self.assertEqual(donation['status'], 'paid')
        self.assertEqual(donation['campaign_slug'], self.campaign.slug)
        self.assertEqual(donation['source_url'], 'https://example.org/give')
        self.assertNotIn(PHONE, response.content.decode())

    def test_verify_works_for_a_direct_organization_donation(self):
        # The org success page reads status/amount/source_url from this too.
        org_type = make_org_type()
        user = User.objects.create_user(email='orgowner@example.com', password='pass')
        org = organization_service.create_organization(
            user, organization_name='Al-Madina Mosque', organization_type_slug=org_type.slug,
        )
        make_donation('SD-VER2', organization=org, source_url='https://example.org/embed')

        response = self._verify('SD-VER2')

        donation = response.data['data']['donation']
        self.assertEqual(donation['status'], 'paid')
        self.assertEqual(donation['source_url'], 'https://example.org/embed')
        self.assertIsNone(donation['campaign_slug'])
        self.assertNotIn('phone', donation)

    def test_unknown_reference_is_404(self):
        self.assertEqual(self._verify('SD-NOPE').status_code, status.HTTP_404_NOT_FOUND)

    @override_settings(THROTTLE_BYPASS=False)
    def test_verify_is_throttled_per_client(self):
        for _ in range(60):
            self.assertNotEqual(self._verify('SD-NOPE').status_code, status.HTTP_429_TOO_MANY_REQUESTS)
        self.assertEqual(self._verify('SD-NOPE').status_code, status.HTTP_429_TOO_MANY_REQUESTS)

    @override_settings(THROTTLE_BYPASS=True)
    def test_throttle_follows_the_bypass_setting(self):
        for _ in range(65):
            self.assertNotEqual(self._verify('SD-NOPE').status_code, status.HTTP_429_TOO_MANY_REQUESTS)


class OwnerDonorListPrivacyTest(APITestCase):
    def setUp(self):
        self.owner = User.objects.create_user(email='owner@example.com', password='pass')
        self.campaign = make_campaign(self.owner)
        donor = User.objects.create_user(email='donor@example.com', password='pass', first_name='Awa', last_name='Jallow')
        make_donation('SD-OWN1', campaign=self.campaign, donor=donor, message='Bismillah')
        make_donation(
            'SD-OWN2', campaign=self.campaign, donor=None,
            donor_name='Fatou Secret', is_anonymous=True,
        )
        self.url = reverse('campaign-donors', kwargs={'slug': self.campaign.slug})

    def test_owner_list_omits_phone_and_payment_reference(self):
        self.client.force_authenticate(user=self.owner)

        response = self.client.get(self.url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data['results']), 2)
        for row in response.data['results']:
            self.assertNotIn('phone', row)
            self.assertNotIn('payment_reference', row)
        self.assertNotIn(PHONE, response.content.decode())

    def test_owner_list_still_has_what_the_donors_tab_renders(self):
        self.client.force_authenticate(user=self.owner)

        rows = {r['donor_name']: r for r in self.client.get(self.url).data['results']}

        self.assertIn('Awa Jallow', rows)
        self.assertEqual(rows['Awa Jallow']['message'], 'Bismillah')
        self.assertIn('Anonymous', rows)
        self.assertTrue(rows['Anonymous']['is_anonymous'])
        for field in ('id', 'amount', 'paid_at', 'created_at'):
            self.assertIn(field, rows['Awa Jallow'])

    def test_non_owner_is_still_refused(self):
        stranger = User.objects.create_user(email='stranger@example.com', password='pass')
        self.client.force_authenticate(user=stranger)
        self.assertEqual(self.client.get(self.url).status_code, status.HTTP_404_NOT_FOUND)


class OrganizationDonationListPrivacyTest(APITestCase):
    def setUp(self):
        org_type = make_org_type()
        self.owner = User.objects.create_user(email='orgowner@example.com', password='pass')
        self.org = organization_service.create_organization(
            self.owner, organization_name='Al-Madina Mosque', organization_type_slug=org_type.slug,
        )
        make_donation('SD-ORG1', organization=self.org, donor=None, donor_name='Ebrima')
        self.url = reverse('organization-donation-list', kwargs={'pk': self.org.pk})

    def _member(self, permissions):
        user = User.objects.create_user(email=f'member{User.objects.count()}@example.com', password='pass')
        role = OrganizationRole.objects.create(
            organization=self.org, name=f'Role {OrganizationRole.objects.count()}', permissions=permissions,
        )
        OrganizationMembership.objects.create(user=user, organization=self.org, role=role)
        return user

    def test_org_owner_list_omits_phone_and_payment_reference(self):
        self.client.force_authenticate(user=self.owner)

        response = self.client.get(self.url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        row = response.data['results'][0]
        self.assertNotIn('phone', row)
        self.assertNotIn('payment_reference', row)
        self.assertNotIn(PHONE, response.content.decode())

    def test_plain_member_with_no_permissions_cannot_read_donor_phones(self):
        # Any member can read this list (membership is the only gate today);
        # what matters here is that the number is no longer in it.
        member = self._member([OrganizationPermission.CREATE_CAMPAIGN])
        self.client.force_authenticate(user=member)

        response = self.client.get(self.url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertNotIn(PHONE, response.content.decode())

    def test_non_member_is_still_refused(self):
        stranger = User.objects.create_user(email='stranger@example.com', password='pass')
        self.client.force_authenticate(user=stranger)
        self.assertEqual(self.client.get(self.url).status_code, status.HTTP_403_FORBIDDEN)


class DonorOwnViewKeepsPhoneTest(APITestCase):
    def test_my_donations_still_returns_the_donors_own_phone(self):
        owner = User.objects.create_user(email='owner@example.com', password='pass')
        campaign = make_campaign(owner)
        donor = User.objects.create_user(email='donor@example.com', password='pass')
        make_donation('SD-MINE1', campaign=campaign, donor=donor)
        self.client.force_authenticate(user=donor)

        response = self.client.get(reverse('my-donations'))

        row = response.data['results'][0]
        self.assertEqual(row['phone'], PHONE)
        self.assertEqual(row['payment_reference'], 'SD-MINE1')
