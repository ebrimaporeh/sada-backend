from django.conf import settings
from django.middleware.csrf import get_token
from rest_framework import status
from rest_framework.exceptions import APIException
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework.permissions import IsAuthenticated, AllowAny
from rest_framework_simplejwt.views import TokenRefreshView
from rest_framework_simplejwt.tokens import RefreshToken
from rest_framework_simplejwt.exceptions import InvalidToken, TokenError
from drf_spectacular.utils import extend_schema

from services import auth_service, consent_service
import services.audit_service as audit_service
from apps.audit.models import AuditLog
from services.google_oauth_service import verify_google_token, get_or_create_google_user, link_google_account
from apps.users.serializers import UserSerializer
from services import step_up_service
from throttling.base import (
    LoginThrottle, LoginEmailThrottle, RegisterThrottle, ResendVerificationThrottle, PasswordResetRequestThrottle, StepUpRequestThrottle,
)
from .cookies import clear_auth_cookies, cookies_enabled, set_auth_cookies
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
        response = Response({
            'success': True,
            'message': 'Login successful.',
            'data': {
                'user': UserSerializer(user, context={'request': request}).data,
                'tokens': tokens,
            },
        })
        if cookies_enabled():
            set_auth_cookies(response, access=tokens['access'], refresh=tokens['refresh'])
        return response


@extend_schema(tags=['Authentication'])
class SafeTokenRefreshView(TokenRefreshView):
    """Bearer mode (refresh token in the body) returns the new tokens in the
    body, as always. With AUTH_COOKIES_ENABLED the new tokens are also set as
    cookies, and a refresh that came from the refresh *cookie* (no body
    token) returns no tokens in the body at all, so a script can't read them."""
    serializer_class = SafeTokenRefreshSerializer

    def post(self, request, *args, **kwargs):
        if not cookies_enabled():
            return super().post(request, *args, **kwargs)

        body_refresh = request.data.get('refresh')
        from_cookie = not body_refresh
        data = {'refresh': request.COOKIES.get(settings.AUTH_REFRESH_COOKIE_NAME, '')} if from_cookie else request.data
        serializer = self.get_serializer(data=data)
        try:
            try:
                serializer.is_valid(raise_exception=True)
            except TokenError as e:
                raise InvalidToken(e.args[0])
        except APIException as exc:
            response = self.handle_exception(exc)
            if from_cookie and response.status_code == status.HTTP_401_UNAUTHORIZED:
                clear_auth_cookies(response)
            return response

        tokens = serializer.validated_data
        if from_cookie:
            response = Response({'success': True, 'message': 'Session refreshed.'})
        else:
            response = Response(tokens, status=status.HTTP_200_OK)
        set_auth_cookies(response, access=tokens.get('access'), refresh=tokens.get('refresh'))
        return response


@extend_schema(tags=['Authentication'])
class CsrfTokenView(APIView):
    """Hands the SPA a CSRF token in the body (it can't read this host's
    cookies) and sets the matching `csrftoken` cookie. Send the token back as
    `X-CSRFToken` on unsafe requests made with cookie auth."""
    permission_classes = [AllowAny]
    authentication_classes = []

    @extend_schema(responses={200: None})
    def get(self, request):
        response = Response({'success': True, 'data': {'csrfToken': get_token(request)}})
        response['Cache-Control'] = 'no-store'
        return response


@extend_schema(tags=['Authentication'])
class LogoutView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        refresh_token = request.data.get('refresh')
        if not refresh_token and cookies_enabled():
            refresh_token = request.COOKIES.get(settings.AUTH_REFRESH_COOKIE_NAME)
        if not refresh_token:
            response = Response(
                {'success': False, 'message': 'Refresh token required.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        else:
            try:
                RefreshToken(refresh_token).blacklist()
            except TokenError:
                pass
            response = Response({'success': True, 'message': 'Logged out successfully.'})
        if cookies_enabled():
            clear_auth_cookies(response)
        return response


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
        response = Response({'success': True, 'message': 'Password changed successfully.', 'data': {'tokens': tokens}})
        if cookies_enabled():
            set_auth_cookies(response, access=tokens['access'], refresh=tokens['refresh'])
        return response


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
        response = Response({'success': True, 'message': 'Password set successfully.', 'data': {'tokens': tokens}})
        if cookies_enabled():
            set_auth_cookies(response, access=tokens['access'], refresh=tokens['refresh'])
        return response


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

        response = Response({
            'success': True,
            'message': 'Login successful via Google.',
            'data': {
                'user': UserSerializer(user, context={'request': request}).data,
                'tokens': tokens,
            },
        }, status=status.HTTP_200_OK)
        if cookies_enabled():
            set_auth_cookies(response, access=tokens['access'], refresh=tokens['refresh'])
        return response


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

