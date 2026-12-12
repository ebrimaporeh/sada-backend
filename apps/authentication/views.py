from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework.permissions import IsAuthenticated, AllowAny
from rest_framework_simplejwt.views import TokenRefreshView
from rest_framework_simplejwt.tokens import RefreshToken
from rest_framework_simplejwt.exceptions import TokenError
from drf_spectacular.utils import extend_schema

from permissions.base import IsAdminUser
from services import auth_service, consent_service
import services.audit_service as audit_service
from apps.audit.models import AuditLog
from services.google_oauth_service import verify_google_token, get_or_create_google_user, link_google_account
from apps.users.serializers import UserSerializer
from services import step_up_service
from throttling.base import (
    LoginThrottle, LoginEmailThrottle, RegisterThrottle, ResendVerificationThrottle, PasswordResetRequestThrottle, StepUpRequestThrottle,
)
from .serializers import (
    RegisterSerializer, LoginSerializer, ChangePasswordSerializer, GoogleOAuthSerializer,
    SetPasswordSerializer, RequestPasswordResetSerializer, StepUpRequestSerializer, SafeTokenRefreshSerializer,
)


@extend_schema(tags=['Authentication'])
class RegisterView(APIView):
    permission_classes = [AllowAny]
    throttle_classes = [RegisterThrottle]

    @extend_schema(request=RegisterSerializer, responses={201: UserSerializer})
    def post(self, request):
        serializer = RegisterSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        user = auth_service.register_user(**serializer.validated_data)
        consent_service.record_terms_acceptance(user, ip_address=consent_service.get_client_ip(request))
        audit_service.log(user, AuditLog.Action.USER_REGISTERED, user, f'{user.full_name} registered')
        return Response({
            'success': True,
            'message': 'Registration successful. Please check your email to verify your account before logging in.',
            'data': {
                'user': UserSerializer(user, context={'request': request}).data,
            },
        }, status=status.HTTP_201_CREATED)


@extend_schema(tags=['Authentication'])
class LoginView(APIView):
    permission_classes = [AllowAny]
    throttle_classes = [LoginThrottle, LoginEmailThrottle]

    @extend_schema(request=LoginSerializer)
    def post(self, request):
        serializer = LoginSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        user, tokens = auth_service.login_user(
            email=serializer.validated_data['email'],
            password=serializer.validated_data['password'],
        )
        audit_service.log(user, AuditLog.Action.USER_LOGGED_IN, user, f'{user.full_name} logged in')
        return Response({
            'success': True,
            'message': 'Login successful.',
            'data': {
                'user': UserSerializer(user, context={'request': request}).data,
                'tokens': tokens,
            },
        })


@extend_schema(tags=['Authentication'])
class SafeTokenRefreshView(TokenRefreshView):
    serializer_class = SafeTokenRefreshSerializer


@extend_schema(tags=['Authentication'])
class LogoutView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        refresh_token = request.data.get('refresh')
        if not refresh_token:
            return Response(
                {'success': False, 'message': 'Refresh token required.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            token = RefreshToken(refresh_token)
            token.blacklist()
        except TokenError:
            pass
        return Response({'success': True, 'message': 'Logged out successfully.'})


@extend_schema(tags=['Authentication'])
class ChangePasswordView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(request=ChangePasswordSerializer)
    def post(self, request):
        serializer = ChangePasswordSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        tokens = auth_service.change_password(
            user=request.user,
            old_password=serializer.validated_data['old_password'],
            new_password=serializer.validated_data['new_password'],
        )
        # Every earlier refresh token was just revoked; this caller gets a
        # fresh pair so their own session carries on.
        return Response({'success': True, 'message': 'Password changed successfully.', 'data': {'tokens': tokens}})


@extend_schema(tags=['Authentication'])
class SetPasswordView(APIView):
    """For accounts with no usable password yet (Google-only signups) -
    see ChangePasswordView for accounts that already have one."""
    permission_classes = [IsAuthenticated]

    @extend_schema(request=SetPasswordSerializer)
    def post(self, request):
        serializer = SetPasswordSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        tokens = auth_service.set_password(user=request.user, new_password=serializer.validated_data['new_password'])
        return Response({'success': True, 'message': 'Password set successfully.', 'data': {'tokens': tokens}})


@extend_schema(tags=['Authentication'])
class StepUpRequestView(APIView):
    """Emails the signed-in account a one-time code for a sensitive action
    (a payout, or adding a payout number). The code is entered in the body of
    that action's own request. Always goes to the account's own address."""
    permission_classes = [IsAuthenticated]
    throttle_classes = [StepUpRequestThrottle]

    @extend_schema(request=StepUpRequestSerializer, responses={200: None})
    def post(self, request):
        serializer = StepUpRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        expires_in = step_up_service.request_user_code(request.user, serializer.validated_data['purpose'])
        return Response({
            'success': True, 'message': 'We emailed you a verification code.',
            'data': {'expires_in': expires_in},
        })


@extend_schema(tags=['Authentication'])
class RequestPasswordResetView(APIView):
    """Shadows django_rest_passwordreset's own request-token endpoint at the
    same URL (see apps/authentication/urls.py). Always answers 200 whether or
    not the address has an account, so it can't be used to find out who is
    registered; the link goes only to the account's own email."""
    permission_classes = [AllowAny]
    throttle_classes = [PasswordResetRequestThrottle]

    @extend_schema(request=RequestPasswordResetSerializer)
    def post(self, request):
        serializer = RequestPasswordResetSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        auth_service.request_password_reset(serializer.validated_data['email'])
        return Response({'status': 'OK'})


@extend_schema(tags=['Authentication'])
class VerifyEmailView(APIView):
    permission_classes = [AllowAny]

    def post(self, request):
        token = request.data.get('token')
        if not token:
            return Response(
                {'success': False, 'message': 'Verification token required.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        auth_service.verify_email(token=token)
        return Response({'success': True, 'message': 'Email verified successfully.'})


@extend_schema(tags=['Authentication'])
class ResendVerificationEmailView(APIView):
    permission_classes = [AllowAny]
    throttle_classes = [ResendVerificationThrottle]

    def post(self, request):
        email = request.data.get('email')
        if not email:
            return Response(
                {'success': False, 'message': 'Email is required.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        auth_service.resend_verification_email(email=email)
        return Response({'success': True, 'message': 'If that email is registered and unverified, a new verification link has been sent.'})


@extend_schema(tags=['Authentication'])
class GoogleOAuthView(APIView):
    permission_classes = [AllowAny]

    @extend_schema(request=GoogleOAuthSerializer)
    def post(self, request):
        serializer = GoogleOAuthSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        id_token_str = serializer.validated_data['id_token']

        # Verify Google token and extract user info
        google_data = verify_google_token(id_token_str)

        # Get or create user
        user, created = get_or_create_google_user(google_data)
        if created:
            # A brand-new account, not a returning user logging back in --
            # the signup page's Google button is gated behind the same
            # Terms checkbox as the email/password form, so this is the
            # equivalent moment to record acceptance for that flow.
            consent_service.record_terms_acceptance(user, ip_address=consent_service.get_client_ip(request))
            audit_service.log(user, AuditLog.Action.USER_REGISTERED, user, f'{user.full_name} registered via Google')
        else:
            audit_service.log(user, AuditLog.Action.USER_LOGGED_IN, user, f'{user.full_name} logged in via Google')

        # Generate JWT tokens
        tokens = auth_service._get_tokens_for_user(user)

        return Response({
            'success': True,
            'message': 'Login successful via Google.',
            'data': {
                'user': UserSerializer(user, context={'request': request}).data,
                'tokens': tokens,
            },
        }, status=status.HTTP_200_OK)


@extend_schema(tags=['Authentication'])
class GoogleLinkView(APIView):
    """Explicitly attach a Google account to the current (already logged-in)
    user, e.g. a 'Connect Google' button in account settings."""
    permission_classes = [IsAuthenticated]

    @extend_schema(request=GoogleOAuthSerializer, responses={200: UserSerializer})
    def post(self, request):
        serializer = GoogleOAuthSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        user = link_google_account(request.user, serializer.validated_data['id_token'])
        return Response({
            'success': True,
            'message': 'Google account connected successfully.',
            'data': {'user': UserSerializer(user, context={'request': request}).data},
        })


# ─── TEMPORARY (SEC-11 Stage 0) - delete once the proxy hop count is confirmed ──
@extend_schema(tags=['Authentication'], exclude=True)
class ProxyDebugView(APIView):
    """Staff-only: shows what the app sees of the request's network path, so
    the number of trusted proxy hops in front of it (NUM_PROXIES) can be read
    off production instead of guessed. Call it through the public API host
    and compare REMOTE_ADDR / X-Forwarded-For with your own public IP.
    Remove this view, its URL and its test in the same branch once confirmed."""
    permission_classes = [IsAdminUser]

    def get(self, request):
        from rest_framework.settings import api_settings
        from utils.client_ip import get_client_ip
        # Values only for proxy/CDN-ish headers; never anything credential-like.
        needles = ('forwarded', 'real-ip', 'cf-', 'true-client', 'x-envoy', 'via')
        blocked = ('authorization', 'cookie', 'token', 'secret', 'key')
        proxy_headers = {
            name: value for name, value in request.headers.items()
            if any(n in name.lower() for n in needles)
            and not any(b in name.lower() for b in blocked)
        }
        return Response({
            'REMOTE_ADDR': request.META.get('REMOTE_ADDR'),
            'X-Forwarded-For': request.META.get('HTTP_X_FORWARDED_FOR'),
            'NUM_PROXIES': api_settings.NUM_PROXIES,
            'resolved_client_ip': get_client_ip(request),
            'proxy_headers': proxy_headers,
        })
