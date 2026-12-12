"""SEC-24: every upload path validates size and type before decoding, decodes
only whitelisted formats under a pixel cap, and turns bad input into a 400."""
import io
from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase
from django.urls import reverse
from PIL import Image
from rest_framework import status
from rest_framework.test import APITestCase

from apps.users.models import User
from services import image_compression
from services.image_compression import MAX_FILES_PER_REQUEST, process_image
from services.logo_processing import process_logo_image
from tests.test_permissions import authed_client


def image_file(fmt='PNG', size=(20, 20), name='a.png', content_type='image/png'):
    buf = io.BytesIO()
    Image.new('RGB', size, 'red').save(buf, format=fmt)
    return SimpleUploadedFile(name, buf.getvalue(), content_type=content_type)


class ProcessImageHardeningTest(SimpleTestCase):
    def test_valid_image_is_converted_to_webp(self):
        out = process_image(image_file())
        self.assertTrue(out.name.endswith('.webp'))

    def test_pillow_pixel_cap_is_set(self):
        self.assertEqual(Image.MAX_IMAGE_PIXELS, image_compression.MAX_IMAGE_PIXELS)

    def test_non_image_bytes_are_a_validation_error(self):
        bad = SimpleUploadedFile('a.png', b'not an image', content_type='image/png')
        with self.assertRaises(ValidationError):
            process_image(bad)

    def test_format_outside_whitelist_is_rejected_even_with_allowed_content_type(self):
        gif = image_file('GIF', name='a.gif', content_type='image/png')
        with self.assertRaises(ValidationError):
            process_image(gif)

    def test_disallowed_content_type_rejected_before_decode(self):
        f = image_file(content_type='image/svg+xml')
        with patch.object(Image, 'open') as opened:
            with self.assertRaises(ValidationError):
                process_image(f)
        opened.assert_not_called()

    def test_oversized_file_rejected_before_decode(self):
        big = SimpleUploadedFile('a.png', b'\0' * (5 * 1024 * 1024 + 1), content_type='image/png')
        with patch.object(Image, 'open') as opened:
            with self.assertRaises(ValidationError):
                process_image(big)
        opened.assert_not_called()

    def test_too_many_pixels_rejected_before_full_decode(self):
        with patch.object(image_compression, 'MAX_IMAGE_PIXELS', 100):
            with self.assertRaises(ValidationError):
                process_image(image_file(size=(20, 20)))

    def test_logo_path_is_validated_too(self):
        bad = SimpleUploadedFile('l.png', b'nope', content_type='image/png')
        with self.assertRaises(ValidationError):
            process_logo_image(bad, transparent_padding=True)
        with self.assertRaises(ValidationError):
            process_logo_image(image_file('GIF', name='l.gif'), transparent_padding=True)

    def test_untyped_file_such_as_google_avatar_is_still_processed(self):
        from django.core.files.base import ContentFile
        raw = ContentFile(image_file().read(), name='google_avatar.jpg')
        self.assertTrue(process_image(raw, profile='avatar').name.endswith('.webp'))


class UploadEndpointTest(APITestCase):
    def setUp(self):
        self.user = User.objects.create_user(email='u@example.com', password='pass12345')
        authed_client(self.client, self.user)
        self.url = reverse('user-me-avatar')

    def test_garbage_upload_is_400_not_500(self):
        bad = SimpleUploadedFile('a.png', b'garbage', content_type='image/png')
        res = self.client.post(self.url, {'avatar': bad}, format='multipart')
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)

    def test_gif_upload_is_400(self):
        res = self.client.post(self.url, {'avatar': image_file('GIF', name='a.gif', content_type='image/gif')}, format='multipart')
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)

    def test_valid_upload_succeeds(self):
        res = self.client.post(self.url, {'avatar': image_file(name='a.png')}, format='multipart')
        self.assertEqual(res.status_code, status.HTTP_200_OK)


class FileCountCapTest(SimpleTestCase):
    def test_cap(self):
        image_compression.check_file_count([None] * MAX_FILES_PER_REQUEST)
        with self.assertRaises(ValidationError):
            image_compression.check_file_count([None] * (MAX_FILES_PER_REQUEST + 1))
