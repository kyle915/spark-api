"""Which uploaded file a person may save on a record (utils/uploaded_files.py)."""

from __future__ import annotations

import time

import pytest
from graphql import GraphQLError

from utils.graphql.gcs_schema import build_upload_blob_name
from utils.stored_links import (
    CATALOG_PICTURE_FOLDERS,
    RECAP_FILE_FOLDERS,
    recap_file_key,
    saved_file_url,
)
from utils.tests.media_links import STORE, old_link, opens_for_good, opens_now, turn_on
from utils.uploaded_files import FileSender, uploaded_by

ME, SOMEONE = 41, 42
OLD = "products/old-can.png"


@pytest.fixture(autouse=True)
def _private_media(settings):
    turn_on(settings)


@pytest.fixture
def at(monkeypatch):
    """Set the clock to ``seconds`` from now."""
    real = time.time

    def move(seconds):
        monkeypatch.setattr("utils.uploaded_files.time.time", lambda: real() + seconds)

    return move


def upload(user_id=ME, path="products/can.png"):
    return build_upload_blob_name(path, user_id)


class TestUploadedBy:
    def test_only_the_person_who_uploaded_it(self):
        key = upload()
        assert uploaded_by(key, ME)
        assert not uploaded_by(key, SOMEONE)
        assert not uploaded_by(key, None)

    def test_only_in_the_folder_it_was_uploaded_to(self):
        name = upload().rsplit("/", 1)[-1]
        for folder in ("documents", "products/studio", "recaps"):
            assert not uploaded_by(f"{folder}/{name}", ME)

    @pytest.mark.parametrize(
        "key",
        [
            None,
            "",
            "products",
            OLD,
            "products/" + "0" * 32 + ".png",
            "products/0f8fad5bd9cb469fa16570867728950e.png",
        ],
    )
    def test_other_names_say_nothing(self, key):
        assert not uploaded_by(key, ME)

    def test_a_changed_name(self):
        key = upload()
        folder, name = key.rsplit("/", 1)
        other = "0" if name[0] != "0" else "1"
        assert not uploaded_by(f"{folder}/{other}{name[1:]}", ME)

    def test_a_week(self, at):
        key = upload()
        at(6 * 86400)
        assert uploaded_by(key, ME)
        at(8 * 86400)
        assert not uploaded_by(key, ME)
        assert uploaded_by(key, ME, any_age=True)
        assert not uploaded_by(key, SOMEONE, any_age=True)


class TestFileSender:
    me = FileSender(ME)
    staff = FileSender(SOMEONE, is_staff=True)

    def test_a_new_upload_in_every_form(self):
        key = upload()
        for value in (key, f"/{key}", STORE + key, old_link(key, days=0)):
            assert self.me.file(value, CATALOG_PICTURE_FOLDERS) == key

    @pytest.mark.parametrize(
        "value",
        [
            OLD,
            STORE + OLD,
            "https://other.example/products/x.png",
            "/api/public/media/o/s0.abc.def/x.png",
            "",
            None,
        ],
    )
    def test_typed_values(self, value):
        with pytest.raises(GraphQLError):
            self.me.file(value, CATALOG_PICTURE_FOLDERS)

    def test_an_ended_link(self):
        with pytest.raises(GraphQLError):
            self.me.file(old_link(OLD), CATALOG_PICTURE_FOLDERS)

    def test_a_new_upload_of_another_kind(self):
        with pytest.raises(GraphQLError):
            self.me.file(upload(path="documents/a.pdf"), CATALOG_PICTURE_FOLDERS)

    def test_what_the_record_holds_can_be_sent_back(self):
        for value in (OLD, STORE + OLD, old_link(OLD)):
            assert self.me.file(value, CATALOG_PICTURE_FOLDERS, saved=[OLD]) == OLD
            assert (
                self.me.file(value, CATALOG_PICTURE_FOLDERS, saved=[None, STORE + OLD])
                == OLD
            )

    def test_staff(self):
        assert self.staff.file(OLD, CATALOG_PICTURE_FOLDERS) == OLD
        for value in ("documents/a.pdf", "https://other.example/products/x.png"):
            with pytest.raises(GraphQLError):
                self.staff.file(value, CATALOG_PICTURE_FOLDERS)

    def test_address_columns_take_other_websites(self):
        for value in ("https://youtu.be/abc", "https://other.example/products/x.png", ""):
            assert self.me.address(value, CATALOG_PICTURE_FOLDERS) == value
        mine = STORE + upload()
        assert self.me.address(mine, CATALOG_PICTURE_FOLDERS) == mine
        for value in (STORE + OLD, old_link(OLD)):
            # A bare key opens nothing in such a column, so it is no proof.
            for saved in ([], [None, OLD, f"/{OLD}"]):
                with pytest.raises(GraphQLError):
                    self.me.address(value, CATALOG_PICTURE_FOLDERS, saved=saved)
            assert self.me.address(value, CATALOG_PICTURE_FOLDERS, saved=[STORE + OLD]) == value


class TestSavedFileUrl:
    def test_a_file_in_its_folder(self):
        for value in (OLD, STORE + OLD, old_link(OLD)):
            assert opens_for_good(saved_file_url(value, CATALOG_PICTURE_FOLDERS)) == OLD
        photo = "recap_files/a.jpg"
        assert opens_now(saved_file_url(photo, RECAP_FILE_FOLDERS)) == photo
        assert opens_for_good(saved_file_url(photo, RECAP_FILE_FOLDERS, durable=True)) == photo

    @pytest.mark.parametrize(
        "value",
        [
            None,
            "",
            "documents/a.pdf",
            STORE + "documents/a.pdf",
            "https://other.example/products/x.png",
            "products/../documents/a.pdf",
        ],
    )
    def test_anything_else_has_no_link(self, value):
        assert saved_file_url(value, CATALOG_PICTURE_FOLDERS) is None

    def test_recap_files_are_not_exports(self):
        assert recap_file_key("recaps/receipts/7/a.jpg") == "recaps/receipts/7/a.jpg"
        for key in ("recaps/exports/a.xlsx", "custom-recaps/exports/a.xlsx", "ba/resume/a"):
            assert recap_file_key(key) is None
