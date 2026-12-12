"""SEC-18 / SEC-19 / SEC-13 (UserAdmin): a staff member holding one delegated
resource must not be able to widen their own access or flip the privileged
account flags."""
from django.contrib import admin
from django.contrib.auth.models import Group
from django.test import RequestFactory, TestCase
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from apps.audit.models import AuditLog
from apps.rbac.models import Role
from apps.users.admin import UserAdmin
from apps.users.models import User
from permissions.roles import Resource, create_role, get_role_resources, set_role_resources
from tests.test_permissions import authed_client


def make_staff(email, role_slug, resources):
    """A staff user in a fresh runtime role holding exactly `resources`."""
    if not Role.objects.filter(slug=role_slug).exists():
        role = create_role(role_slug.replace('-', ' '))
        assert role.slug == role_slug
    set_role_resources(role_slug, resources)
    return User.objects.create_user(email=email, password='pass12345', role=role_slug)


class RoleEscalationTest(APITestCase):
    def setUp(self):
        self.manager = make_staff('mgr@example.com', 'rolemgr', [Resource.ROLES_MANAGE])
        authed_client(self.client, self.manager)

    def test_cannot_edit_own_role(self):
        url = reverse('admin-role-permissions-update', args=['rolemgr'])
        res = self.client.patch(url, {'resources': [Resource.ROLES_MANAGE, Resource.FINANCES_VIEW]}, format='json')
        self.assertEqual(res.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(get_role_resources('rolemgr'), {Resource.ROLES_MANAGE})

    def test_can_still_edit_another_role(self):
        url = reverse('admin-role-permissions-update', args=['moderator'])
        res = self.client.patch(url, {'resources': [Resource.AUDIT_VIEW]}, format='json')
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(get_role_resources('moderator'), {Resource.AUDIT_VIEW})

    def test_cannot_assign_self_a_role(self):
        admin_user = User.objects.create_user(email='adm@example.com', password='pass12345', role='admin')
        authed_client(self.client, admin_user)
        res = self.client.post(
            reverse('admin-staff-role-change', args=[admin_user.id]), {'role': 'moderator'}, format='json',
        )
        self.assertEqual(res.status_code, status.HTTP_403_FORBIDDEN)
        admin_user.refresh_from_db()
        self.assertEqual(admin_user.role, 'admin')

    def test_reserved_role_names_are_rejected(self):
        for name in ('Admin', 'user', 'Premium', ' ADMIN '):
            res = self.client.post(reverse('admin-role-permissions-list'), {'name': name, 'resources': []}, format='json')
            self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST, name)
        self.assertFalse(Role.objects.filter(slug__in=['admin', 'user', 'premium']).exists())
        self.assertFalse(Group.objects.filter(name__in=['admin', 'user', 'premium']).exists())

    def test_normal_role_names_still_work(self):
        res = self.client.post(reverse('admin-role-permissions-list'), {'name': 'Auditor', 'resources': []}, format='json')
        self.assertEqual(res.status_code, status.HTTP_201_CREATED)


class UserFlagEditTest(APITestCase):
    def setUp(self):
        self.target = User.objects.create_user(email='target@example.com', password='pass12345')
        self.editor = make_staff('editor@example.com', 'usereditor', [Resource.USERS_VIEW, Resource.USERS_EDIT])
        self.url = reverse('user-detail', args=[self.target.id])

    def test_users_edit_alone_cannot_change_is_verified_or_is_active(self):
        authed_client(self.client, self.editor)
        for payload in ({'is_verified': True}, {'is_active': False}):
            res = self.client.patch(self.url, payload, format='json')
            self.assertEqual(res.status_code, status.HTTP_403_FORBIDDEN, payload)
        self.target.refresh_from_db()
        self.assertFalse(self.target.is_verified)
        self.assertTrue(self.target.is_active)
        self.assertFalse(AuditLog.objects.filter(action=AuditLog.Action.USER_PROFILE_UPDATED).exists())

    def test_unchanged_flag_values_do_not_need_verifications_edit(self):
        authed_client(self.client, self.editor)
        res = self.client.patch(self.url, {'is_active': True, 'first_name': 'Neo'}, format='json')
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.target.refresh_from_db()
        self.assertEqual(self.target.first_name, 'Neo')

    def test_with_verifications_edit_the_change_applies_and_is_audited(self):
        set_role_resources('usereditor', [Resource.USERS_VIEW, Resource.USERS_EDIT, Resource.VERIFICATIONS_EDIT])
        authed_client(self.client, self.editor)
        res = self.client.patch(self.url, {'is_verified': True}, format='json')
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.target.refresh_from_db()
        self.assertTrue(self.target.is_verified)
        row = AuditLog.objects.get(action=AuditLog.Action.USER_PROFILE_UPDATED)
        self.assertEqual(row.actor, self.editor)
        self.assertEqual(row.metadata, {'is_verified': {'from': False, 'to': True}})


class UserAdminReadonlyTest(TestCase):
    def setUp(self):
        self.model_admin = UserAdmin(User, admin.site)
        self.factory = RequestFactory()

    def _readonly(self, **flags):
        request = self.factory.get('/')
        request.user = User(email='x@example.com', **flags)
        return set(self.model_admin.get_readonly_fields(request))

    def test_staff_non_superuser_cannot_edit_privilege_fields(self):
        self.assertTrue({'is_superuser', 'is_staff', 'role', 'groups', 'user_permissions'} <= self._readonly(is_staff=True))

    def test_superuser_can_edit_them(self):
        self.assertFalse({'is_superuser', 'is_staff', 'role', 'groups', 'user_permissions'} & self._readonly(is_staff=True, is_superuser=True))
