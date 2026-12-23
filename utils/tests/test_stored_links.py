"""Links to our own files that were saved in a column (utils/stored_links.py)."""

from __future__ import annotations

import pytest

from utils.private_media import TokenExpired, mint_token
from utils.stored_links import (
    BA_PROFILE_FOLDERS,
    BRAND_HELP_FOLDERS,
    JOB_FILE_FOLDERS,
    USER_PICTURE_FOLDERS,
    healed_link,
    healed_rows,
    link_to_save,
    own_key,
)
from utils.tests.media_links import (
    API,
    STORE,
    old_link,
    opens_for_good,
    opens_now,
    turn_on,
)

KEY = "training-assets/7/guide.pdf"


@pytest.fixture(autouse=True)
def _private_media(settings):
    turn_on(settings)


class TestOwnKey:
    @pytest.mark.parametrize(
        "value",
        [
            STORE + KEY,
            "http://storage.googleapis.com/bkt/" + KEY,
            STORE + KEY + "?X-Goog-Signature=abc&X-Goog-Expires=3600",
            "https://bkt.storage.googleapis.com/" + KEY,
            "https://storage.cloud.google.com/bkt/" + KEY,
            "gs://bkt/" + KEY,
            f"  {STORE}{KEY}  ",
        ],
    )
    def test_our_own_bucket(self, value):
        assert own_key(value) == KEY

    def test_spaces_and_signs_in_the_name(self):
        assert own_key(STORE + "training-assets/7/a%20%231.pdf") == (
            "training-assets/7/a #1.pdf"
        )

    def test_media_link_of_any_age(self):
        assert own_key(old_link(KEY)) == KEY
        assert own_key(f"{API}/api/public/media/o/{mint_token(KEY, durable=True)}") == KEY

    @pytest.mark.parametrize(
        "value",
        [
            None,
            "",
            "https://example.com/" + KEY,
            "https://example.com/bkt/" + KEY,
            "https://storage.googleapis.com/other-bucket/" + KEY,
            "https://storage.googleapis.com/bkt-other/" + KEY,
            "https://other.storage.googleapis.com/" + KEY,
            "https://storage.googleapis.com@example.com/bkt/" + KEY,
            "https://storage.googleapis.com.example.com/bkt/" + KEY,
            "gs://other-bucket/" + KEY,
            "ftp://storage.googleapis.com/bkt/" + KEY,
            KEY,
            "/training/abc",
            STORE + "training-assets/../documents/a.pdf",
            STORE + "training-assets/%2e%2e/documents/a.pdf",
            STORE,
            "https://[bad/" + KEY,
            f"{API}/api/public/media/o/s0.AAAA.BBBB/guide.pdf",
        ],
    )
    def test_everything_else_is_not_ours(self, value):
        assert own_key(value) is None


class TestHealedLink:
    @pytest.mark.parametrize("make", [lambda: STORE + KEY, lambda: old_link(KEY)])
    def test_becomes_a_lasting_link(self, make):
        url = healed_link(make(), BRAND_HELP_FOLDERS)
        assert url.startswith(f"{API}/api/public/media/o/")
        assert url.endswith("/guide.pdf")
        assert opens_for_good(url) == KEY

    def test_short_kind_on_request(self):
        url = healed_link(STORE + KEY, BRAND_HELP_FOLDERS, durable=False)
        assert opens_now(url) == KEY
        with pytest.raises(TokenExpired):
            opens_for_good(url)

    @pytest.mark.parametrize(
        "value",
        [
            "https://example.com/a b?x=1#part",
            "https://www.youtube.com/watch?v=abc",
            "/training/abc",
            "",
            None,
        ],
    )
    def test_outside_addresses_are_untouched(self, value):
        assert healed_link(value, BRAND_HELP_FOLDERS) == value

    @pytest.mark.parametrize(
        "folders",
        [BRAND_HELP_FOLDERS, JOB_FILE_FOLDERS, BA_PROFILE_FOLDERS, USER_PICTURE_FOLDERS],
    )
    @pytest.mark.parametrize(
        "key",
        [
            "documents/a.pdf",
            "recaps/a.jpg",
            "recaps/receipts/a.jpg",
            "recap_files/checkin/a.jpg",
            "chat_attachments/a.png",
            "consumer-receipts/1/a.jpg",
            "connecteam-imports/a.pdf",
            "exports/a.xlsx",
            "campaign-reports/a.pdf",
            "case-drops/1/2/a.jpg",
            "provider-submissions/tenant-1/a.jpg",
            "brand-kit/pitch-cover/1/a.jpg",
            "somethingnew/a.pdf",
            "a.pdf",
        ],
    )
    def test_other_folders_are_never_signed(self, folders, key):
        for value in (STORE + key, key, old_link(key)):
            assert healed_link(value, folders) == value

    def test_personal_folders_are_not_open_to_brand_columns(self):
        for key in ("ba/resumes/a.pdf", "users/a.jpg"):
            for folders in (BRAND_HELP_FOLDERS, JOB_FILE_FOLDERS):
                assert healed_link(STORE + key, folders) == STORE + key

    def test_a_bare_key_is_never_signed(self):
        for value in (KEY, "uploads/a.pdf", "ba/a.jpg"):
            for folders in (BRAND_HELP_FOLDERS, JOB_FILE_FOLDERS, BA_PROFILE_FOLDERS):
                assert healed_link(value, folders) == value

    def test_with_private_media_off_the_plain_address_comes_back(self, settings):
        settings.PRIVATE_MEDIA_ENABLED = False
        assert healed_link(STORE + KEY, BRAND_HELP_FOLDERS) == STORE + KEY
        assert healed_link(old_link(KEY), BRAND_HELP_FOLDERS) == STORE + KEY

    def test_rows_are_copied(self):
        rows = [{"label": "Guide", "url": STORE + KEY}, {"label": "X", "url": "/x"}]
        healed = healed_rows(rows, BRAND_HELP_FOLDERS)
        assert opens_for_good(healed[0]["url"]) == KEY
        assert healed[1] == rows[1]
        assert rows[0]["url"] == STORE + KEY


class TestLinkToSave:
    def test_a_one_day_link_is_saved_as_a_lasting_one(self):
        saved = link_to_save(old_link(KEY, days=0), BRAND_HELP_FOLDERS, 500)
        assert opens_for_good(saved) == KEY
        # Saving it again changes nothing.
        assert link_to_save(saved, BRAND_HELP_FOLDERS, 500) == saved

    def test_a_link_that_does_not_fit_is_left_alone(self):
        assert link_to_save(STORE + KEY, BRAND_HELP_FOLDERS, 60) == STORE + KEY

    def test_other_values_are_left_alone(self):
        for value in ("https://example.com/a.pdf", STORE + "documents/a.pdf", ""):
            assert link_to_save(value, BRAND_HELP_FOLDERS, 500) == value
