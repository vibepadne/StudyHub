import shutil
import json
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from . import ai
from .models import (
    CloudAccount,
    DriveUploadSession,
    GoogleDriveAppConfig,
    Material,
    SharedAccess,
    Subject,
    Topic,
)
from .views import _collection_key, _group_anchor

TEMP_MEDIA = tempfile.mkdtemp()


@override_settings(MEDIA_ROOT=TEMP_MEDIA)
class SharedCombineTests(TestCase):
    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(TEMP_MEDIA, ignore_errors=True)
        super().tearDownClass()

    def setUp(self):
        self.owner = User.objects.create_user("alice", password="test12345")
        self.recipient = User.objects.create_user("bob", password="test12345")
        self.stranger = User.objects.create_user("carol", password="test12345")
        self.subject = Subject.objects.create(
            owner=self.owner, name="Physics", class_level="Grade 10"
        )
        self.topic = Topic.objects.create(subject=self.subject, name="Waves")
        self.material_a = Material.objects.create(
            topic=self.topic,
            owner=self.owner,
            title="Wave notes",
            file=SimpleUploadedFile("notes.txt", b"wave notes"),
            file_type="doc",
        )
        self.material_b = Material.objects.create(
            topic=self.topic,
            owner=self.owner,
            title="Wave slides",
            file=SimpleUploadedFile("slides.txt", b"wave slides"),
            file_type="doc",
        )
        # Combining now relays documents into the receiver's own Google
        # Drive (never this server's storage): connect the recipient and
        # stand in a fake Drive client for the relay.
        account = CloudAccount.objects.create(
            user=self.recipient, provider_email="bob@example.com"
        )
        account.set_refresh_token("fake-refresh")
        account.save(update_fields=["refresh_token_encrypted"])
        fake = _FakeDriveClient()
        for target, kwargs in [
            ("materials.views.drive_client_for", {"return_value": fake}),
            ("materials.views.ensure_topic_folder", {"return_value": "folder1"}),
        ]:
            started = patch(target, **kwargs).start()
            self.addCleanup(started.stop)
        self.client.force_login(self.recipient)

    def _share(self, *, with_topic=None, with_subject=None, password=""):
        share = SharedAccess(shared_by=self.owner, shared_with=self.recipient)
        if with_subject is not None:
            share.subject = with_subject
        else:
            share.topic = with_topic
        share.set_password(password)
        share.save()
        return share

    def _post_combine(self, **data):
        return self.client.post(reverse("shared-combine"), data)

    def _messages(self, response):
        return [m.message for m in response.wsgi_request._messages]

    def test_combine_single_document_only(self):
        share = self._share(with_topic=self.topic)
        response = self._post_combine(
            material_ids=str(self.material_a.pk),
            destination="new",
            subject_name="Exam prep",
            class_level="Grade 10",
            topic_name="From friends",
        )
        # After combine, user is taken directly to the viewer for the new subject
        self.assertEqual(response.status_code, 302)
        self.assertIn("/viewer/", response.url)
        new_subject = Subject.objects.get(owner=self.recipient, name="Exam prep")
        topic = new_subject.topics.get(name="From friends")
        titles = set(topic.materials.values_list("title", flat=True))
        self.assertEqual(titles, {"Wave notes"})
        copied = topic.materials.get()
        # The copy lives in the recipient's Drive, not on this server.
        self.assertTrue(copied.is_cloud)
        self.assertTrue(copied.external_name.startswith("notes"))
        self.assertTrue(copied.external_name.endswith(".txt"))
        self.assertFalse(copied.file)

    def test_combine_default_topic_name(self):
        share = self._share(with_topic=self.topic)
        self._post_combine(
            material_ids=str(self.material_a.pk),
            destination="new",
            subject_name="Mixed",
            class_level="Grade 11",
            topic_name="",
        )
        subject = Subject.objects.get(owner=self.recipient, name="Mixed")
        self.assertTrue(subject.topics.filter(name="Shared material").exists())

    def test_combine_documents_from_different_people(self):
        other_owner = User.objects.create_user("dave", password="test12345")
        other_subject = Subject.objects.create(
            owner=other_owner, name="Chemistry", class_level="Grade 10"
        )
        other_topic = Topic.objects.create(subject=other_subject, name="Acids")
        acid_doc = Material.objects.create(
            topic=other_topic,
            owner=other_owner,
            title="Acid notes",
            file=SimpleUploadedFile("acids.txt", b"acids"),
            file_type="doc",
        )
        self._share(with_topic=self.topic)
        SharedAccess.objects.create(
            shared_by=other_owner, shared_with=self.recipient, subject=other_subject
        )
        self._post_combine(
            material_ids=f"{self.material_b.pk},{acid_doc.pk}",
            destination="new",
            subject_name="Combined",
            class_level="Grade 10",
        )
        subject = Subject.objects.get(owner=self.recipient, name="Combined")
        titles = set(
            Material.objects.filter(topic__subject=subject).values_list("title", flat=True)
        )
        self.assertEqual(titles, {"Wave slides", "Acid notes"})

    def test_combine_into_existing_topic(self):
        my_subject = Subject.objects.create(
            owner=self.recipient, name="My folder", class_level="Grade 10"
        )
        my_topic = Topic.objects.create(subject=my_subject, name="Inbox")
        self._share(with_topic=self.topic)
        self._post_combine(
            material_ids=f"{self.material_a.pk},{self.material_b.pk}",
            destination="existing",
            topic_id=str(my_topic.pk),
        )
        self.assertEqual(my_topic.materials.count(), 2)

    def test_locked_share_hides_documents_until_unlocked_then_stays_unlocked(self):
        share = self._share(with_topic=self.topic, password="pass1234")

        page = self.client.get(reverse("shared-lists"))
        self.assertNotContains(page, "doc-check")
        self.assertContains(page, "locked")
        # The locked collection's topic and documents are not visible either.
        self.assertNotContains(page, "Waves")
        self.assertNotContains(page, "Wave notes")
        self.assertNotContains(page, "Wave slides")

        response = self._post_combine(
            material_ids=str(self.material_a.pk),
            destination="new",
            subject_name="Locked test",
            class_level="Grade 10",
        )
        self.assertRedirects(response, reverse("shared-lists"))
        self.assertFalse(
            Subject.objects.filter(owner=self.recipient, name="Locked test").exists()
        )

        wrong = self.client.post(
            reverse("shared-unlock", args=[share.pk]), {"password": "nope"}
        )
        self.assertEqual(wrong.status_code, 302)
        share.refresh_from_db()
        self.assertIsNone(share.unlocked_at)

        ok = self.client.post(
            reverse("shared-unlock", args=[share.pk]), {"password": "pass1234"}
        )
        # Unlocking goes back to the shared page, anchored to the collection
        # that was just unlocked — it does not pop open a viewer.
        self.assertEqual(
            ok.url,
            f"{reverse('shared-lists')}#{_group_anchor(_collection_key(share))}",
        )
        share.refresh_from_db()
        self.assertIsNotNone(share.unlocked_at)

        browser = Client()
        browser.force_login(self.recipient)
        opened = browser.get(reverse("shared-open", args=[share.pk]))
        self.assertEqual(opened.status_code, 200)
        self.assertTemplateUsed(opened, "sharing/shared_viewer.html")

        page = self.client.get(reverse("shared-lists"))
        self.assertContains(page, "share-topic-check")
        self.assertContains(page, "doc-check")

        response = self._post_combine(
            material_ids=str(self.material_a.pk),
            destination="new",
            subject_name="Locked test",
            class_level="Grade 10",
        )
        self.assertEqual(response.status_code, 302)
        self.assertIn("/viewer/", response.url)
        subject = Subject.objects.get(owner=self.recipient, name="Locked test")
        self.assertEqual(
            Material.objects.filter(topic__subject=subject).count(), 1
        )

    def test_cannot_combine_documents_without_access(self):
        stranger_subject = Subject.objects.create(
            owner=self.stranger, name="Secret", class_level="Grade 12"
        )
        stranger_topic = Topic.objects.create(subject=stranger_subject, name="Hidden")
        secret_doc = Material.objects.create(
            topic=stranger_topic,
            owner=self.stranger,
            title="Secret doc",
            file=SimpleUploadedFile("secret.txt", b"secret"),
            file_type="doc",
        )
        self._share(with_topic=self.topic)
        response = self._post_combine(
            material_ids=f"{self.material_a.pk},{secret_doc.pk}",
            destination="new",
            subject_name="Sneaky",
            class_level="Grade 10",
        )
        msgs = self._messages(response)
        self.assertTrue(any("skipped" in m for m in msgs))
        subject = Subject.objects.get(owner=self.recipient, name="Sneaky")
        titles = set(
            Material.objects.filter(topic__subject=subject).values_list("title", flat=True)
        )
        self.assertEqual(titles, {"Wave notes"})

    def test_all_denied_documents_combine_nothing(self):
        stranger_subject = Subject.objects.create(
            owner=self.stranger, name="Secret", class_level="Grade 12"
        )
        stranger_topic = Topic.objects.create(subject=stranger_subject, name="Hidden")
        secret_doc = Material.objects.create(
            topic=stranger_topic,
            owner=self.stranger,
            title="Secret doc",
            file=SimpleUploadedFile("secret.txt", b"secret"),
            file_type="doc",
        )
        response = self._post_combine(
            material_ids=str(secret_doc.pk),
            destination="new",
            subject_name="Nope",
            class_level="Grade 10",
        )
        self.assertRedirects(response, reverse("shared-lists"))
        self.assertFalse(Subject.objects.filter(owner=self.recipient).exists())

    def test_requires_selection(self):
        response = self._post_combine(
            material_ids="",
            destination="new",
            subject_name="X",
            class_level="Y",
        )
        msgs = self._messages(response)
        self.assertTrue(any("Tick at least one document" in m for m in msgs))

    def test_bubble_share_clears_dashboard_selection_after_sharing(self):
        # The dashboard remembers ticked documents in localStorage; the
        # bubble-share form is flagged so share_form.js drops that remembered
        # selection once the documents are shared, and the dashboard re-syncs
        # when the browser restores it from the back/forward cache.
        response = self.client.get(reverse("bubble-share"))
        self.assertContains(response, 'data-clear-bubble-selection="1"')
        from django.contrib.staticfiles import finders

        js_path = finders.find("js/share_form.js")
        with open(js_path, encoding="utf-8") as handle:
            js = handle.read()
        self.assertIn('localStorage.removeItem("studyhub:bubble-selection")', js)

    def test_new_subject_fields_required(self):
        self._share(with_topic=self.topic)
        response = self._post_combine(
            material_ids=str(self.material_a.pk),
            destination="new",
            subject_name="   ",
            class_level="",
        )
        msgs = self._messages(response)
        self.assertTrue(any("name and class" in m for m in msgs))
        self.assertFalse(Subject.objects.exclude(owner=self.owner).exists())

    def test_shared_lists_page_shows_combine_ui(self):
        self._share(with_topic=self.topic)
        response = self.client.get(reverse("shared-lists"))
        self.assertContains(response, 'id="combine-form"')
        self.assertContains(response, "doc-check")
        self.assertContains(response, "share-topic-check")
        self.assertContains(response, "Wave notes")


@override_settings(MEDIA_ROOT=TEMP_MEDIA)
class SharedListLockAndOrderTests(TestCase):
    """Locked collections are listed recent-first but reveal nothing until unlocked."""

    def setUp(self):
        self.owner = User.objects.create_user("lockowner", password="test12345")
        self.recipient = User.objects.create_user("lockrecv", password="test12345")
        self.subject = Subject.objects.create(
            owner=self.owner, name="Physics", class_level="Grade 10"
        )
        self.topic = Topic.objects.create(subject=self.subject, name="Optics")
        self.old_doc = Material.objects.create(
            topic=self.topic,
            owner=self.owner,
            title="Old locked notes",
            file=SimpleUploadedFile("old.txt", b"old"),
            file_type="doc",
        )
        self.new_doc = Material.objects.create(
            topic=self.topic,
            owner=self.owner,
            title="New open notes",
            file=SimpleUploadedFile("new.txt", b"new"),
            file_type="doc",
        )
        self.locked_share = SharedAccess(
            shared_by=self.owner, shared_with=self.recipient, material=self.old_doc
        )
        self.locked_share.set_password("secret123")
        self.locked_share.group_title = "Old batch"
        self.locked_share.save()
        self.open_share = SharedAccess.objects.create(
            shared_by=self.owner,
            shared_with=self.recipient,
            material=self.new_doc,
            group_title="New batch",
        )
        # Make the lock strictly older so order is deterministic.
        from django.utils import timezone

        self.locked_share.created_at = timezone.now() - timezone.timedelta(days=3)
        self.locked_share.save(update_fields=["created_at"])
        self.client.force_login(self.recipient)

    def test_locked_contents_hidden_but_collection_listed(self):
        page = self.client.get(reverse("shared-lists"))
        # Both collections are listed recent-first...
        self.assertContains(page, "Old batch")
        self.assertContains(page, "New batch")
        self.assertContains(page, "New open notes")
        content = page.content.decode()
        self.assertLess(content.find("New batch"), content.find("Old batch"))
        # ...the locked collection shows its password prompt...
        self.assertContains(page, "Enter password")
        self.assertContains(page, "is-locked")
        # ...but none of its documents are visible or selectable.
        self.assertNotContains(page, "Old locked notes")
        self.assertNotContains(page, f'data-material-id="{self.old_doc.pk}"')
        self.assertContains(page, f'data-material-id="{self.new_doc.pk}"')
        # ...locked-only combined viewer bounces to the password page...
        response = self.client.get(
            reverse("shared-combined") + f"?materials={self.old_doc.pk}"
        )
        self.assertEqual(response.status_code, 302)
        self.assertIn(str(self.locked_share.pk), response.url)
        # ...and the subject viewer shows only the unlocked document.
        viewer = self.client.get(reverse("subject-viewer", args=[self.subject.pk]))
        self.assertEqual(viewer.status_code, 200)
        self.assertContains(viewer, "New open notes")
        self.assertNotContains(viewer, "Old locked notes")

    def test_unlock_reveals_locked_documents(self):
        self.client.post(
            reverse("shared-unlock", args=[self.locked_share.pk]),
            {"password": "secret123"},
        )
        page = self.client.get(reverse("shared-lists"))
        self.assertContains(page, "share-child-check doc-check")
        self.assertContains(page, "Old locked notes")
        viewer = self.client.get(reverse("subject-viewer", args=[self.subject.pk]))
        self.assertContains(viewer, "Old locked notes")
        self.assertContains(viewer, "New open notes")

    def test_unlock_redirects_to_collection_on_shared_page(self):
        response = self.client.post(
            reverse("shared-unlock", args=[self.locked_share.pk]),
            {"password": "secret123"},
        )
        anchor = _group_anchor(_collection_key(self.locked_share))
        # Entering the password goes back to /shared/, anchored to the
        # unlocked collection — it never opens a viewer.
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, f"{reverse('shared-lists')}#{anchor}")
        # The shared page carries that anchor so the browser can scroll to it.
        page = self.client.get(reverse("shared-lists"))
        self.assertContains(page, f'id="{anchor}"')
        # ...and the collection is unlocked in place, ready to be viewed there.
        self.assertContains(page, "Old locked notes")
        self.assertContains(page, f'data-material-id="{self.old_doc.pk}"')

    def test_locked_collection_can_be_selected_and_deleted(self):
        page = self.client.get(reverse("shared-lists"))
        # The locked collection exposes a collection-level checkbox that
        # carries its share ids so it can be removed without unlocking it...
        self.assertContains(page, f'data-share-ids="{self.locked_share.pk}"')
        # ...while its documents stay hidden and are not individually
        # selectable.
        self.assertNotContains(page, f'data-material-id="{self.old_doc.pk}"')
        response = self.client.post(
            reverse("shared-delete-selected"),
            {"share_ids": str(self.locked_share.pk)},
        )
        self.assertRedirects(response, reverse("shared-lists"))
        self.assertFalse(
            SharedAccess.objects.filter(pk=self.locked_share.pk).exists()
        )
        page = self.client.get(reverse("shared-lists"))
        self.assertNotContains(page, "Old batch")
        # The unlocked collection is untouched.
        self.assertContains(page, "New batch")

    def test_locked_batch_deleted_as_one_collection(self):
        import uuid

        second_doc = Material.objects.create(
            topic=self.topic,
            owner=self.owner,
            title="Second locked doc",
            file=SimpleUploadedFile("second-locked.txt", b"x"),
            file_type="doc",
        )
        # One collection: both rows share the password group and title.
        self.locked_share.password_group = uuid.uuid4()
        self.locked_share.save(update_fields=["password_group"])
        sibling = SharedAccess(
            shared_by=self.owner,
            shared_with=self.recipient,
            material=second_doc,
            group_title="Old batch",
            password_group=self.locked_share.password_group,
        )
        sibling.set_password("secret123")
        sibling.save()
        page = self.client.get(reverse("shared-lists"))
        expected_ids = ",".join(
            str(pk) for pk in sorted([self.locked_share.pk, sibling.pk])
        )
        self.assertContains(page, f'data-share-ids="{expected_ids}"')
        # Removing the selected collection removes every share row in it.
        response = self.client.post(
            reverse("shared-delete-selected"), {"share_ids": expected_ids}
        )
        self.assertRedirects(response, reverse("shared-lists"))
        self.assertFalse(
            SharedAccess.objects.filter(
                pk__in=[self.locked_share.pk, sibling.pk]
            ).exists()
        )
        page = self.client.get(reverse("shared-lists"))
        self.assertNotContains(page, "Old batch")

    def test_enter_password_link_opens_password_page(self):
        import re

        page = self.client.get(reverse("shared-lists"))
        match = re.search(r'href="(/shared/(\d+)/\?unlock=1)"[^>]*>Enter password', page.content.decode())
        self.assertIsNotNone(match)
        # The button targets the still-locked share...
        self.assertEqual(int(match.group(2)), self.locked_share.pk)
        # ...and opens the password form, not the viewer.
        form_page = self.client.get(match.group(1))
        self.assertEqual(form_page.status_code, 200)
        self.assertContains(form_page, "lock-form")
        self.assertContains(form_page, 'name="password"')

    def test_unlock_param_forwards_past_unlocked_share(self):
        import uuid

        from django.utils import timezone

        extra_doc = Material.objects.create(
            topic=self.topic,
            owner=self.owner,
            title="Extra locked notes",
            file=SimpleUploadedFile("extra.txt", b"extra"),
            file_type="doc",
        )
        open_doc = Material.objects.create(
            topic=self.topic,
            owner=self.owner,
            title="Extra open notes",
            file=SimpleUploadedFile("extra-open.txt", b"extra open"),
            file_type="doc",
        )
        sibling = SharedAccess(
            shared_by=self.owner,
            shared_with=self.recipient,
            material=extra_doc,
            group_title="Old batch",
            password_group=uuid.uuid4(),
        )
        sibling.set_password("sibling123")
        sibling.save()
        # Simulate a partially-unlocked batch: same group, one row open.
        batch_pg = sibling.password_group
        opened = SharedAccess.objects.create(
            shared_by=self.owner,
            shared_with=self.recipient,
            material=open_doc,
            group_title="Old batch",
            password_group=batch_pg,
            unlocked_at=timezone.now(),
        )
        response = self.client.get(f"/shared/{opened.pk}/?unlock=1")
        self.assertEqual(response.status_code, 302)
        self.assertIn(f"/shared/{sibling.pk}/", response.url)
        form_page = self.client.get(response.url)
        self.assertContains(form_page, "lock-form")

    def test_same_title_batches_unlock_independently(self):
        import uuid

        second_doc = Material.objects.create(
            topic=self.topic,
            owner=self.owner,
            title="Second locked notes",
            file=SimpleUploadedFile("second.txt", b"second"),
            file_type="doc",
        )
        # Same visible title, but a different share batch (own password).
        batch2 = SharedAccess(
            shared_by=self.owner,
            shared_with=self.recipient,
            material=second_doc,
            group_title="Old batch",
            password_group=uuid.uuid4(),
        )
        batch2.set_password("other1234")
        batch2.save()
        # Unlock only the first batch.
        self.client.post(
            reverse("shared-unlock", args=[self.locked_share.pk]),
            {"password": "secret123"},
        )
        page = self.client.get(reverse("shared-lists"))
        # The two batches remain separate collections...
        self.assertContains(page, "Old batch")
        self.assertContains(page, "Enter password")
        # ...the unlocked batch reveals and offers its document...
        self.assertContains(page, "Old locked notes")
        self.assertContains(page, f'data-material-id="{self.old_doc.pk}"')
        # ...while the still-locked batch hides its documents entirely.
        self.assertNotContains(page, "Second locked notes")
        self.assertNotContains(page, f'data-material-id="{second_doc.pk}"')
        # Unlocking the second batch reveals it too.
        self.client.post(
            reverse("shared-unlock", args=[batch2.pk]),
            {"password": "other1234"},
        )
        page = self.client.get(reverse("shared-lists"))
        self.assertContains(page, "Second locked notes")
        self.assertContains(page, f'data-material-id="{second_doc.pk}"')
        self.assertNotContains(page, "Enter password")


@override_settings(MEDIA_ROOT=TEMP_MEDIA)
class SharedListPaginationTests(TestCase):
    """Five collections ("bubbles") per section, See more adds five more,
    newest first."""

    def setUp(self):
        import uuid

        from django.utils import timezone

        self.owner = User.objects.create_user("pageowner", password="test12345")
        self.recipient = User.objects.create_user("pagerecv", password="test12345")
        self.subject = Subject.objects.create(
            owner=self.owner, name="Paged", class_level="G1"
        )
        self.topic = Topic.objects.create(subject=self.subject, name="T")
        base = timezone.now() - timezone.timedelta(days=10)
        self.batch_docs = []
        batch_pg = uuid.uuid4()
        for i in range(3):
            doc = Material.objects.create(
                topic=self.topic,
                owner=self.owner,
                title=f"Paged batch doc {i + 1}",
                file=SimpleUploadedFile(f"b{i}.txt", b"x"),
                file_type="doc",
            )
            share = SharedAccess.objects.create(
                shared_by=self.owner,
                shared_with=self.recipient,
                material=doc,
                group_title="Batch",
                password_group=batch_pg,
            )
            share.created_at = base + timezone.timedelta(days=5 + i)
            share.save(update_fields=["created_at"])
            self.batch_docs.append(doc)
        self.single_docs = []
        for i in range(5):
            doc = Material.objects.create(
                topic=self.topic,
                owner=self.owner,
                title=f"Paged single {i + 1}",
                file=SimpleUploadedFile(f"s{i}.txt", b"x"),
                file_type="doc",
            )
            share = SharedAccess.objects.create(
                shared_by=self.owner, shared_with=self.recipient, material=doc
            )
            share.created_at = base + timezone.timedelta(days=i)
            share.save(update_fields=["created_at"])
            self.single_docs.append(doc)
        self.client.force_login(self.recipient)

    def _section(self, page, marker):
        content = page.content.decode()
        return content.split(marker, 1)[1].split("</section>", 1)[0]

    def test_first_five_collections_visible_rest_behind_see_more(self):
        page = self.client.get(reverse("shared-lists"))
        chunk = self._section(page, 'id="section-received"')
        # Newest first: five collections (bubbles) stay visible — the
        # three-file batch plus singles 5..2 — and the oldest single waits
        # behind a "See more" button that reports how many collections
        # remain.
        self.assertEqual(chunk.count('<div class="share-group" id='), 5)
        self.assertEqual(chunk.count("share-group share-extra hidden"), 1)
        self.assertIn("See more (1 more collections)", chunk)
        self.assertIn(">5</span> of 6 collections", chunk)
        # Every document is still in the markup (JS reveals the rest), and
        # the newest bubble appears before the oldest.
        content = page.content.decode()
        for doc in self.batch_docs:
            self.assertContains(page, doc.title)
        oldest_pos = content.find("Paged single 1")
        newest_pos = content.find("Paged batch doc 3")
        self.assertTrue(0 <= newest_pos < oldest_pos)

    def test_see_more_button_absent_when_five_or_fewer_files(self):
        reader = User.objects.create_user("pagereader", password="test12345")
        for i in range(3):
            doc = Material.objects.create(
                topic=self.topic,
                owner=self.owner,
                title=f"Few doc {i + 1}",
                file=SimpleUploadedFile(f"f{i}.txt", b"x"),
                file_type="doc",
            )
            SharedAccess.objects.create(
                shared_by=self.owner, shared_with=reader, material=doc
            )
        self.client.force_login(reader)
        page = self.client.get(reverse("shared-lists"))
        chunk = self._section(page, 'id="section-received"')
        self.assertNotIn("See more", chunk)
        self.assertNotIn("share-extra", chunk)
        self.assertIn(">3</span> of 3 collections", chunk)

    def test_given_section_paginates_too(self):
        self.client.force_login(self.owner)
        page = self.client.get(reverse("shared-lists"))
        received = self._section(page, 'id="section-received"')
        given = self._section(page, 'id="section-given"')
        self.assertNotIn("See more", received)
        self.assertEqual(given.count('<div class="share-group" id='), 5)
        self.assertEqual(given.count("share-group share-extra hidden"), 1)
        self.assertIn("See more (1 more collections)", given)
        self.assertIn(">5</span> of 6 collections", given)

    def test_many_files_within_first_five_collections_all_visible(self):
        """Paging counts collections, not files: seven files spread over
        four collections all stay visible, with no See more."""
        import uuid

        from django.utils import timezone

        reader = User.objects.create_user("pagestraddle", password="test12345")
        for name, count in [("Straddle A", 3), ("Straddle B", 2), ("Straddle C", 1), ("Straddle D", 1)]:
            pg = uuid.uuid4()
            for i in range(count):
                doc = Material.objects.create(
                    topic=self.topic,
                    owner=self.owner,
                    title=f"Straddle {name} doc {i + 1}",
                    file=SimpleUploadedFile(f"st{name}{i}.txt", b"x"),
                    file_type="doc",
                )
                SharedAccess.objects.create(
                    shared_by=self.owner,
                    shared_with=reader,
                    material=doc,
                    group_title=name,
                    password_group=pg,
                )
        self.client.force_login(reader)
        page = self.client.get(reverse("shared-lists"))
        chunk = self._section(page, 'id="section-received"')
        # Four collections holding seven files never get cut off — only
        # the fifth collection onward would hide behind "See more".
        self.assertEqual(chunk.count('<div class="share-group" id='), 4)
        self.assertNotIn("share-extra", chunk)
        self.assertNotIn("See more", chunk)
        self.assertIn(">4</span> of 4 collections", chunk)

    def test_single_collection_larger_than_page_stays_whole(self):
        import uuid

        reader = User.objects.create_user("pagebig", password="test12345")
        pg = uuid.uuid4()
        for i in range(7):
            doc = Material.objects.create(
                topic=self.topic,
                owner=self.owner,
                title=f"Big doc {i + 1}",
                file=SimpleUploadedFile(f"big{i}.txt", b"x"),
                file_type="doc",
            )
            SharedAccess.objects.create(
                shared_by=self.owner,
                shared_with=reader,
                material=doc,
                group_title="Big",
                password_group=pg,
            )
        self.client.force_login(reader)
        page = self.client.get(reverse("shared-lists"))
        chunk = self._section(page, 'id="section-received"')
        # A single collection with seven files cannot be split across pages.
        self.assertEqual(chunk.count('<div class="share-group" id='), 1)
        self.assertNotIn("share-extra", chunk)
        self.assertNotIn("See more", chunk)
        self.assertIn(">1</span> of 1 collections", chunk)

    def test_separate_actions_with_same_title_stay_separate(self):
        import uuid

        reader = User.objects.create_user("pagegrouping", password="test12345")
        first_pg = uuid.uuid4()
        rows = [
            ("Same title doc 1", first_pg),
            ("Same title doc 2", uuid.uuid4()),  # separate action, same title
            ("Same title doc 3", first_pg),  # same action as doc 1
        ]
        for i, (title, pg) in enumerate(rows):
            doc = Material.objects.create(
                topic=self.topic,
                owner=self.owner,
                title=title,
                file=SimpleUploadedFile(f"grp{i}.txt", b"x"),
                file_type="doc",
            )
            SharedAccess.objects.create(
                shared_by=self.owner,
                shared_with=reader,
                material=doc,
                group_title="Same name",
                password_group=pg,
            )
        self.client.force_login(reader)
        page = self.client.get(reverse("shared-lists"))
        chunk = self._section(page, 'id="section-received"')
        # Two sharing actions (two password groups) = two collections even
        # though they reuse the title, and no See more is needed.
        self.assertEqual(chunk.count('<div class="share-group" id='), 2)
        self.assertNotIn("See more", chunk)
        # Documents of one action stay together in a single collection.
        self.assertIn("Same title doc 1", chunk)
        self.assertIn("Same title doc 3", chunk)

    def test_locked_newest_listed_without_contents(self):
        for doc in self.batch_docs:
            share = SharedAccess.objects.get(
                shared_by=self.owner, shared_with=self.recipient, material=doc
            )
            share.set_password("locked123")
            share.save(update_fields=["password"])
        page = self.client.get(reverse("shared-lists"))
        # The locked bubble stays listed (newest first) with its prompt, but
        # none of its documents are visible or selectable until unlocked.
        self.assertContains(page, "Batch")
        self.assertContains(page, "is-locked")
        self.assertContains(page, "Enter password")
        for doc in self.batch_docs:
            self.assertNotContains(page, doc.title)
            self.assertNotContains(page, f'data-material-id="{doc.pk}"')
        self.assertContains(page, f'data-material-id="{self.single_docs[-1].pk}"')


@override_settings(MEDIA_ROOT=TEMP_MEDIA)
class SharedRecencyOrderTests(TestCase):
    """Shared collections and their documents are listed newest-first."""

    def setUp(self):
        self.owner = User.objects.create_user("recowner", password="test12345")
        self.recipient = User.objects.create_user("recrecv", password="test12345")
        self.subject = Subject.objects.create(
            owner=self.owner, name="History", class_level="G7"
        )
        self.topic = Topic.objects.create(subject=self.subject, name="Modern")
        self.client.force_login(self.recipient)

    def _doc(self, title, name):
        return Material.objects.create(
            topic=self.topic,
            owner=self.owner,
            title=title,
            file=SimpleUploadedFile(name, b"x"),
            file_type="doc",
        )

    def _shift_share_time(self, share, **delta):
        from django.utils import timezone

        share.created_at = timezone.now() + timezone.timedelta(**delta)
        share.save(update_fields=["created_at"])

    def test_received_collections_newest_first(self):
        older = self._doc("Older doc", "older.txt")
        newer = self._doc("Newer doc", "newer.txt")
        older_share = SharedAccess.objects.create(
            shared_by=self.owner,
            shared_with=self.recipient,
            material=older,
            group_title="Older collection",
        )
        newer_share = SharedAccess.objects.create(
            shared_by=self.owner,
            shared_with=self.recipient,
            material=newer,
            group_title="Newer collection",
        )
        self._shift_share_time(older_share, days=-2)
        self._shift_share_time(newer_share, minutes=-5)
        page = self.client.get(reverse("shared-lists"))
        self.assertContains(page, "Newer collection")
        self.assertContains(page, "Older collection")
        content = page.content.decode()
        self.assertLess(
            content.find("Newer collection"), content.find("Older collection")
        )

    def test_given_collections_newest_first(self):
        self.client.force_login(self.owner)
        older = self._doc("Given older", "golder.txt")
        newer = self._doc("Given newer", "gnewer.txt")
        older_share = SharedAccess.objects.create(
            shared_by=self.owner,
            shared_with=self.recipient,
            material=older,
            group_title="Given old",
        )
        newer_share = SharedAccess.objects.create(
            shared_by=self.owner,
            shared_with=self.recipient,
            material=newer,
            group_title="Given new",
        )
        self._shift_share_time(older_share, days=-3)
        self._shift_share_time(newer_share, hours=-1)
        page = self.client.get(reverse("shared-lists"))
        self.assertContains(page, "Given old")
        self.assertContains(page, "Given new")
        content = page.content.decode()
        self.assertLess(content.find("Given new"), content.find("Given old"))

    def test_documents_inside_collection_newest_first(self):
        first = self._doc("Uploaded first", "first.txt")
        second = self._doc("Uploaded second", "second.txt")
        # Recency (uploaded_at) decides the display order, not pk order.
        from django.utils import timezone

        Material.objects.filter(pk=first.pk).update(uploaded_at=timezone.now())
        Material.objects.filter(pk=second.pk).update(
            uploaded_at=timezone.now() - timezone.timedelta(days=1)
        )
        SharedAccess.objects.create(
            shared_by=self.owner,
            shared_with=self.recipient,
            subject=self.subject,
            group_title="History docs",
        )
        page = self.client.get(reverse("shared-lists"))
        self.assertContains(page, "Uploaded first")
        self.assertContains(page, "Uploaded second")
        content = page.content.decode()
        self.assertLess(
            content.find("Uploaded first"), content.find("Uploaded second")
        )

    def test_shared_viewer_documents_newest_first(self):
        self._doc("Early notes", "early.txt")
        self._doc("Late notes", "late.txt")
        share = SharedAccess.objects.create(
            shared_by=self.owner, shared_with=self.recipient, subject=self.subject
        )
        page = self.client.get(reverse("shared-open", args=[share.pk]))
        self.assertEqual(page.status_code, 200)
        content = page.content.decode()
        self.assertLess(content.find("Late notes"), content.find("Early notes"))

    def test_combined_viewer_documents_newest_first(self):
        older = self._doc("Combined older", "co.txt")
        newer = self._doc("Combined newer", "cn.txt")
        SharedAccess.objects.create(
            shared_by=self.owner, shared_with=self.recipient, subject=self.subject
        )
        page = self.client.get(
            reverse("shared-combined") + f"?materials={older.pk},{newer.pk}"
        )
        self.assertEqual(page.status_code, 200)
        content = page.content.decode()
        self.assertLess(
            content.find("Combined newer"), content.find("Combined older")
        )

    def test_combined_viewer_back_link_defaults_to_shared_list(self):
        doc = self._doc("Shared back link", "shared-back.txt")
        SharedAccess.objects.create(
            shared_by=self.owner, shared_with=self.recipient, material=doc
        )
        page = self.client.get(
            reverse("shared-combined") + f"?materials={doc.pk}"
        )
        self.assertContains(page, "Back to shared list")
        self.assertContains(page, f'href="{reverse("shared-lists")}"')
        self.assertNotContains(page, "Back to topics")

    def test_combined_viewer_back_link_returns_to_topics_page(self):
        own_subject = Subject.objects.create(
            owner=self.recipient, name="My subject", class_level="G8"
        )
        own_topic = Topic.objects.create(subject=own_subject, name="My topic")
        own_doc = Material.objects.create(
            topic=own_topic,
            owner=self.recipient,
            title="My document",
            file=SimpleUploadedFile("mine.txt", b"mine"),
            file_type="doc",
        )
        page = self.client.get(
            reverse("shared-combined")
            + f"?materials={own_doc.pk}&from=topics&subject={own_subject.pk}"
        )
        self.assertContains(page, "Back to topics")
        self.assertContains(
            page, f'href="{reverse("dashboard-subject", args=[own_subject.pk])}"'
        )
        self.assertNotContains(page, "Back to shared list")

    def test_combined_viewer_topics_back_link_rejects_foreign_subject(self):
        own_subject = Subject.objects.create(
            owner=self.recipient, name="Mine", class_level="G8"
        )
        own_topic = Topic.objects.create(subject=own_subject, name="Mine")
        own_doc = Material.objects.create(
            topic=own_topic,
            owner=self.recipient,
            title="Mine",
            file=SimpleUploadedFile("mine2.txt", b"mine"),
            file_type="doc",
        )
        page = self.client.get(
            reverse("shared-combined")
            + f"?materials={own_doc.pk}&from=topics&subject={self.subject.pk}"
        )
        self.assertContains(page, "Back to topics")
        self.assertContains(page, f'href="{reverse("dashboard")}"')

    def test_shared_viewer_back_link_returns_to_shared_list(self):
        doc = self._doc("Single shared doc", "single.txt")
        share = SharedAccess.objects.create(
            shared_by=self.owner, shared_with=self.recipient, material=doc
        )
        page = self.client.get(reverse("shared-open", args=[share.pk]))
        self.assertContains(page, "Back to shared list")
        self.assertContains(page, f'href="{reverse("shared-lists")}"')

    def test_locked_collection_hides_topic_and_documents(self):
        topic = Topic.objects.create(subject=self.subject, name="Hidden topic")
        Material.objects.create(
            topic=topic,
            owner=self.owner,
            title="Hidden document",
            file=SimpleUploadedFile("hidden.txt", b"x"),
            file_type="doc",
        )
        share = SharedAccess.objects.create(
            shared_by=self.owner,
            shared_with=self.recipient,
            topic=topic,
            group_title="Vault",
        )
        share.set_password("lock1234")
        share.save()
        page = self.client.get(reverse("shared-lists"))
        # The locked collection is listed with its prompt...
        self.assertContains(page, "Vault")
        self.assertContains(page, "Enter password")
        # ...but its topic, subject and documents stay hidden.
        self.assertNotContains(page, "Hidden topic")
        self.assertNotContains(page, "History")
        self.assertNotContains(page, "Hidden document")
        # Unlocking reveals the contents.
        self.client.post(
            reverse("shared-unlock", args=[share.pk]), {"password": "lock1234"}
        )
        page = self.client.get(reverse("shared-lists"))
        self.assertContains(page, "Hidden topic")
        self.assertContains(page, "Hidden document")


class FakeResponse:
    def __init__(self, status_code=200, json_data=None, text=""):
        self.status_code = status_code
        self._json = json_data or {}
        self.text = text

    def json(self):
        return self._json


@override_settings(GEMINI_API_KEY="AQ.Ab8RN6RealTestKey", GEMINI_MODEL="")
class AiAskTests(TestCase):
    def setUp(self):
        cache.clear()
        ai._preferred_model = None
        self.user = User.objects.create_user("student", password="test12345")
        self.client.force_login(self.user)
        self.subject = Subject.objects.create(
            owner=self.user, name="Biology", class_level="Grade 11"
        )
        self.topic = Topic.objects.create(subject=self.subject, name="Cells")
        Material.objects.create(
            topic=self.topic,
            owner=self.user,
            title="Cell notes",
            file=SimpleUploadedFile("cells.txt", b"Cells have mitochondria."),
            file_type="doc",
        )

    def tearDown(self):
        ai._preferred_model = None

    def _ask(self, **payload):
        body = {"question": "What is in these notes?", "subject_id": self.subject.pk}
        body.update(payload)
        return self.client.post(
            reverse("ai-ask"),
            data=json_dumps(body),
            content_type="application/json",
        )

    def test_requires_login(self):
        client = Client()
        response = client.post(reverse("ai-ask"), data="{}", content_type="application/json")
        self.assertEqual(response.status_code, 302)

    def test_missing_subject_returns_400_json(self):
        response = self.client.post(
            reverse("ai-ask"),
            data=json_dumps({"question": "hi"}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("error", response.json())

    def test_inaccessible_subject_returns_404_json(self):
        stranger = User.objects.create_user("strangerx", password="test12345")
        foreign = Subject.objects.create(
            owner=stranger, name="Secrets", class_level="Grade 12"
        )
        response = self._ask(subject_id=foreign.pk)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["error"], "That subject isn't available to you.")

    @patch("materials.ai.requests.post")
    def test_ask_success(self, mock_post):
        mock_post.return_value = FakeResponse(
            json_data={
                "candidates": [{"content": {"parts": [{"text": "Mitochondria!"}]}}]
            }
        )
        response = self._ask()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["answer"], "Mitochondria!")
        self.assertTrue(mock_post.called)

    @patch("materials.ai.time.sleep", lambda *_: None)
    @patch("materials.ai.requests.post")
    def test_all_models_busy_returns_502(self, mock_post):
        mock_post.return_value = FakeResponse(status_code=503, text="overloaded")
        response = self._ask()
        self.assertEqual(response.status_code, 502)
        self.assertIn("busy", response.json()["error"])

    @patch("materials.ai.requests.post")
    def test_oauth_style_key_is_accepted(self, mock_post):
        mock_post.return_value = FakeResponse(
            json_data={"candidates": [{"content": {"parts": [{"text": "hi!"}]}}]}
        )
        response = self._ask()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["answer"], "hi!")

    @patch("materials.ai.time.sleep", lambda *_: None)
    @patch("materials.ai.requests.post")
    def test_working_model_is_remembered_and_tried_first(self, mock_post):
        fallback_models = ai.FALLBACK_MODELS

        def side_effect(url, **kwargs):
            requested = url.split("/models/")[1].split(":")[0]
            if requested == settings_model():
                return FakeResponse(status_code=503, text="overloaded")
            if requested == fallback_models[0]:
                return FakeResponse(status_code=503, text="overloaded")
            return FakeResponse(
                json_data={"candidates": [{"content": {"parts": [{"text": "ok"}]}}]}
            )

        def settings_model():
            from django.conf import settings as dj_settings

            return dj_settings.GEMINI_MODEL or ""

        mock_post.side_effect = side_effect
        first = self._ask()
        self.assertEqual(first.status_code, 200)
        working = ai._preferred_model
        self.assertIsNotNone(working)
        self.assertNotIn(working, ("", None))

        mock_post.reset_mock()
        second = self._ask()
        self.assertEqual(second.status_code, 200)
        first_url = mock_post.call_args_list[0][0][0]
        self.assertIn(f"/models/{working}:", first_url)

    @override_settings(GEMINI_API_KEY="")
    def test_missing_key_reports_not_configured(self):
        response = self._ask()
        self.assertEqual(response.status_code, 503)
        self.assertIn("GEMINI_API_KEY", response.json()["error"])

    @patch("materials.ai.requests.post")
    def test_rejected_key_reports_configuration_problem(self, mock_post):
        mock_post.return_value = FakeResponse(status_code=401, text="unauthorized")
        response = self._ask()
        self.assertEqual(response.status_code, 503)
        self.assertIn("rejected the API key", response.json()["error"])

    def test_empty_question_rejected(self):
        response = self.client.post(
            reverse("ai-ask"),
            data=json_dumps({"question": "   ", "subject_id": self.subject.pk}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)


class GlobalSearchTests(TestCase):
    def setUp(self):
        from django.utils import timezone

        self.owner = User.objects.create_user("alice", password="test12345")
        self.recipient = User.objects.create_user("bob", password="test12345")
        self.stranger = User.objects.create_user("carol", password="test12345")
        self.subject = Subject.objects.create(
            owner=self.owner, name="Physics", class_level="Grade 10"
        )
        self.topic = Topic.objects.create(subject=self.subject, name="Waves")
        self.notes = Material.objects.create(
            topic=self.topic,
            owner=self.owner,
            title="Wave notes",
            file=SimpleUploadedFile(
                "notes.txt", b"Amplitude decides the energy of the wave. ZeppelinX."
            ),
            file_type="doc",
        )
        self.slides = Material.objects.create(
            topic=self.topic,
            owner=self.owner,
            title="Quantum slides",
            file=SimpleUploadedFile("slides.txt", b"unrelated content here"),
            file_type="doc",
        )

        # bob's own material
        own_subject = Subject.objects.create(
            owner=self.recipient, name="Botany", class_level="Grade 10"
        )
        own_topic = Topic.objects.create(subject=own_subject, name="Ferns")
        Material.objects.create(
            topic=own_topic,
            owner=self.recipient,
            title="Fern care guide",
            file=SimpleUploadedFile("fern.txt", b"Keep ferns humid"),
            file_type="doc",
        )

        self.locked_topic_share = SharedAccess(
            shared_by=self.owner, shared_with=self.recipient, topic=self.topic
        )
        self.locked_topic_share.set_password("secret1")
        self.locked_topic_share.save()

        self.unlocked_subject_share = SharedAccess(
            shared_by=self.owner, shared_with=self.stranger, subject=self.subject
        )
        self.unlocked_subject_share.set_password("")
        self.unlocked_subject_share.unlocked_at = timezone.now()
        self.unlocked_subject_share.save()
        self._tz = timezone
        self.client.force_login(self.recipient)

    def _search(self, q, client=None):
        return (client or self.client).get(reverse("global-search"), {"q": q})

    def _owner_search(self, q):
        owner_client = Client()
        owner_client.force_login(self.owner)
        return self._search(q, owner_client)

    def _groups(self, data):
        return {g["label"]: g["items"] for g in data["groups"]}

    def _flat(self, data):
        return [item for group in data["groups"] for item in group["items"]]

    def test_requires_login(self):
        response = Client().get(reverse("global-search"), {"q": "waves"})
        self.assertEqual(response.status_code, 302)

    def test_short_query_returns_empty(self):
        response = self._search("w")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["groups"], [])

    def test_subject_match_for_owner(self):
        data = self._owner_search("phys").json()
        groups = self._groups(data)
        self.assertIn("Subjects", groups)
        item = groups["Subjects"][0]
        self.assertIn("Physics", item["title"])
        self.assertTrue(item["url"].startswith("/viewer/subject/"))

    def test_class_level_match_found(self):
        data = self._owner_search("grade 10").json()
        self.assertIn("Subjects", self._groups(data))

    def test_topic_match_links_to_anchor(self):
        data = self._owner_search("wav").json()
        topics = self._groups(data).get("Topics")
        self.assertTrue(topics)
        self.assertEqual(topics[0]["title"], "Waves")
        self.assertTrue(topics[0]["url"].endswith(f"#topic-{self.topic.pk}"))

    def test_document_title_match(self):
        data = self._owner_search("quantum").json()
        docs = self._groups(data).get("Documents")
        self.assertTrue(docs)
        titles = {i["title"] for i in docs}
        self.assertEqual(titles, {"Quantum slides"})

    def test_passage_match_with_snippet(self):
        data = self._owner_search("amplitude").json()
        passages = self._groups(data).get("Inside documents")
        self.assertTrue(passages)
        item = passages[0]
        self.assertIn("Amplitude", item["snippet"])
        self.assertEqual(item["title"], "Wave notes")
        self.assertTrue(item["url"].endswith(f"#topic-{self.topic.pk}"))

    def test_snippet_finds_unique_word_case_insensitive(self):
        data = self._owner_search("zeppelinx").json()
        passages = self._groups(data).get("Inside documents")
        self.assertTrue(passages)
        self.assertEqual(passages[0]["title"], "Wave notes")

    def test_locked_share_hidden_until_unlocked(self):
        data = self._search("wav").json()  # bob searching
        self.assertFalse(self._flat(data))

        share = SharedAccess.objects.get(pk=self.locked_topic_share.pk)
        share.unlocked_at = self._tz.now()
        share.save(update_fields=["unlocked_at"])
        data = self._search("wav").json()
        flat = self._flat(data)
        self.assertTrue(flat)
        self.assertTrue(any("/shared/" in i["url"] for i in flat))

    def test_unlocked_shared_subject_searchable_by_recipient(self):
        client = Client()
        client.force_login(self.stranger)
        data = self._search("quantum", client).json()
        flat = self._flat(data)
        doc_item = next(i for i in flat if i["title"] == "Quantum slides")
        self.assertIn("/shared/", doc_item["url"])

    def test_stranger_cannot_see_private_material(self):
        client = Client()
        client.force_login(User.objects.create_user("mallory", password="test12345"))
        data = self._search("botany", client).json()
        self.assertFalse(self._flat(data))

    def test_lazy_indexing_backfills_missing_rows(self):
        from materials.models import MaterialTextIndex

        MaterialTextIndex.objects.all().delete()
        data = self._owner_search("zeppelinx").json()
        passages = self._groups(data).get("Inside documents")
        self.assertTrue(passages)
        self.assertEqual(
            MaterialTextIndex.objects.filter(material=self.notes).count(), 1
        )

    def test_navbar_search_bar_rendered_on_pages(self):
        response = self.client.get(reverse("dashboard"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="nav-search-trigger"')
        self.assertContains(response, 'id="cmdk-backdrop"')
        self.assertContains(response, "command_palette.js")


@override_settings(GEMINI_API_KEY="AIzaFakeTestKey", GEMINI_MODEL="")
class AiQuickAskTests(TestCase):
    def setUp(self):
        cache.clear()
        ai._preferred_model = None
        self.user = User.objects.create_user("student", password="test12345")
        self.client.force_login(self.user)

    def tearDown(self):
        ai._preferred_model = None

    def _post(self, payload):
        return self.client.post(
            reverse("ai-quick-ask"),
            data=json_dumps(payload),
            content_type="application/json",
        )

    def test_requires_login(self):
        response = Client().post(reverse("ai-quick-ask"), data="{}", content_type="application/json")
        self.assertEqual(response.status_code, 302)

    @patch("materials.ai.requests.post")
    def test_quick_ask_success_without_context(self, mock_post):
        mock_post.return_value = FakeResponse(
            json_data={"candidates": [{"content": {"parts": [{"text": "42"}]}}]}
        )
        response = self._post({"question": "Meaning of life?"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["answer"], "42")

        sent_payload = mock_post.call_args.kwargs["json"]
        system_text = sent_payload["system_instruction"]["parts"][0]["text"]
        # No study material block may be appended for the context-free ask.
        self.assertEqual(system_text.strip(), ai.SYSTEM_PROMPT.strip())

    def test_empty_question_rejected(self):
        response = self._post({"question": ""})
        self.assertEqual(response.status_code, 400)

    @override_settings(GEMINI_API_KEY="")
    def test_missing_key_reports_not_configured(self):
        response = self._post({"question": "hi"})
        self.assertEqual(response.status_code, 503)
        self.assertIn("GEMINI_API_KEY", response.json()["error"])


def json_dumps(payload):
    import json

    return json.dumps(payload)


@override_settings(
    STORAGES={
        "default": {"BACKEND": "materials.storage.DatabaseStorage"},
        "staticfiles": {
            "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"
        },
    }
)
class DatabaseStorageTests(TestCase):
    """Uploads must work when files are stored in Postgres (Vercel)."""

    def _serve(self, material, user):
        # The /media/ route is registered at URL-import time only when DEBUG is
        # on, so call the view directly (Django's test runner forces DEBUG off).
        from django.http import Http404
        from django.test import RequestFactory

        from .views import protected_media

        request = RequestFactory().get(material.file.url)
        request.user = user
        try:
            return protected_media(request, material.file.name)
        except Http404:
            return SimpleNamespace(status_code=404)

    def test_upload_and_serve_file_from_database(self):
        # Legacy local materials (not yet migrated to Drive) still live in
        # the configured storage backend — DatabaseStorage on Vercel — and
        # must keep serving through protected_media during migration.
        from .models import StoredBlob

        user = User.objects.create_user("dbstorage", password="test12345")
        subject = Subject.objects.create(owner=user, name="DB", class_level="G1")
        topic = Topic.objects.create(subject=subject, name="T")
        self.client.force_login(user)

        material = Material.objects.create(
            topic=topic,
            owner=user,
            title="db",
            file=SimpleUploadedFile("db.txt", b"hello from db"),
            file_type="doc",
        )
        self.assertTrue(StoredBlob.objects.filter(name=material.file.name).exists())

        served = self._serve(material, user)
        self.assertEqual(served.status_code, 200)
        self.assertEqual(b"".join(served.streaming_content), b"hello from db")

    def test_serving_requires_permission(self):
        from .models import StoredBlob

        owner = User.objects.create_user("dbowner", password="test12345")
        subject = Subject.objects.create(owner=owner, name="DB", class_level="G1")
        topic = Topic.objects.create(subject=subject, name="T")
        material = Material.objects.create(
            topic=topic,
            owner=owner,
            title="Secret",
            file=SimpleUploadedFile("secret.txt", b"secret"),
            file_type="doc",
        )
        self.assertTrue(StoredBlob.objects.filter(name=material.file.name).exists())

        stranger = User.objects.create_user("dbstranger", password="test12345")
        self.assertEqual(self._serve(material, stranger).status_code, 404)
        self.assertEqual(self._serve(material, owner).status_code, 200)


class DashboardNoReloadGlitchTests(TestCase):
    """Creating subjects/topics and uploading must update the page in
    place — a list-wide reload after each action rebuilt every card,
    flickered, jumped scroll and destroyed in-progress upload forms."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        from django.contrib.staticfiles import finders

        with open(finders.find("js/dashboard.js"), encoding="utf-8") as handle:
            cls.js = handle.read()

    def _segment(self, start, end):
        return self.js.split(start, 1)[1].split(end, 1)[0]

    def test_create_subject_swaps_placeholder_without_grid_reload(self):
        segment = self._segment("async function createSubject", "function opts_headers")
        self.assertIn("buildSubjectCard(created)", segment)
        self.assertIn("insertSubjectCard(card, created)", segment)
        # The reload may only remain as a never-taken fallback.
        self.assertLess(segment.index("buildSubjectCard(created)"), segment.index("await loadSubjects()"))

    def test_add_topic_swaps_placeholder_without_list_reload(self):
        segment = self._segment("async function addTopic", "// Build the real material row")
        self.assertIn("buildTopicCard(created, [])", segment)
        self.assertIn("placeholder.replaceWith(node)", segment)
        self.assertLess(segment.index("buildTopicCard(created, [])"), segment.index("await loadTopics("))

    def test_load_topics_swaps_atomically_without_scroll_jump(self):
        segment = self._segment("async function loadTopics", "async function addTopic")
        # One-paint swap after all data arrives, guarded against stale
        # responses overwriting a newer subject.
        self.assertIn("replaceChildren(fragment)", segment)
        self.assertIn("topicsRequestId", segment)
        self.assertIn("Loading topics", segment)
        # No auto-scroll to the remembered topic on open.
        self.assertNotIn("restoreTopicPosition(subjectId)", segment)

    def test_upload_swaps_row_without_topics_reload(self):
        segment = self._segment("async function uploadMaterial", "/* ---------- Wire up")
        self.assertNotIn("await loadTopics(", segment)
        self.assertIn("materialListItem(created", segment)


@override_settings(MEDIA_ROOT=TEMP_MEDIA)
class SharedLogicRegressionTests(TestCase):
    """Regression tests for logical errors found in the sharing feature."""

    def setUp(self):
        self.owner = User.objects.create_user("shareowner2", password="test12345")
        self.recipient = User.objects.create_user("sharerecv2", password="test12345")
        self.subject = Subject.objects.create(
            owner=self.owner, name="Sharing", class_level="G1"
        )
        self.topic = Topic.objects.create(subject=self.subject, name="Waves")
        self.doc = Material.objects.create(
            topic=self.topic,
            owner=self.owner,
            title="Wave notes",
            file=SimpleUploadedFile("waves.txt", b"waves"),
            file_type="doc",
        )

    def test_subject_access_endpoint_handles_material_shares(self):
        # Current shares are material-level; the access endpoint used to
        # dereference share.topic.name (None for these) and 500, and
        # mislabelled the share kind as a topic.
        SharedAccess.objects.create(
            shared_by=self.owner, shared_with=self.recipient, material=self.doc
        )
        self.client.force_login(self.owner)
        response = self.client.get(f"/api/subjects/{self.subject.pk}/access/")
        self.assertEqual(response.status_code, 200, response.content[:300])
        [entry] = response.json()
        self.assertEqual(entry["kind"], "material")
        self.assertEqual(entry["topic_name"], "Waves")
        self.assertEqual(entry["material_title"], "Wave notes")

    def test_combine_skips_material_whose_file_is_missing(self):
        import os

        SharedAccess.objects.create(
            shared_by=self.owner, shared_with=self.recipient, topic=self.topic
        )
        bad = Material.objects.create(
            topic=self.topic,
            owner=self.owner,
            title="Missing file doc",
            file=SimpleUploadedFile("gone.txt", b"gone"),
            file_type="doc",
        )
        os.remove(os.path.join(TEMP_MEDIA, bad.file.name))
        # The recipient must have Drive connected to receive the good doc.
        account = CloudAccount.objects.create(
            user=self.recipient, provider_email="recv@example.com"
        )
        account.set_refresh_token("fake-refresh")
        account.save(update_fields=["refresh_token_encrypted"])
        fake = _FakeDriveClient()
        for target, kwargs in [
            ("materials.views.drive_client_for", {"return_value": fake}),
            ("materials.views.ensure_topic_folder", {"return_value": "folder1"}),
        ]:
            started = patch(target, **kwargs).start()
            self.addCleanup(started.stop)
        self.client.force_login(self.recipient)
        response = self.client.post(
            reverse("shared-combine"),
            {
                "material_ids": f"{self.doc.pk},{bad.pk}",
                "destination": "new",
                "subject_name": "Combined rescue",
                "class_level": "G1",
            },
        )
        self.assertEqual(response.status_code, 302, response.content[:300])
        subject = Subject.objects.get(owner=self.recipient, name="Combined rescue")
        titles = list(
            Material.objects.filter(topic__subject=subject).values_list("title", flat=True)
        )
        self.assertEqual(titles, ["Wave notes"])

    def test_single_unprotected_share_still_gets_a_batch_group(self):
        # Without a password_group, separate single-document shares with
        # the same generated title merged into one collection downstream.
        self.client.force_login(self.owner)
        response = self.client.post(
            reverse("share-subject", args=[self.subject.pk]),
            {
                "recipient_ids": str(self.recipient.pk),
                "password": "",
                "password_confirm": "",
                "title": "",
            },
        )
        self.assertEqual(response.status_code, 302, response.content[:300])
        share = SharedAccess.objects.get(material=self.doc)
        self.assertIsNotNone(share.password_group)

    def test_share_form_js_sends_once_and_checks_response(self):
        from django.contrib.staticfiles import finders

        with open(finders.find("js/share_form.js"), encoding="utf-8") as handle:
            js = handle.read()
        # The old handler fired fetch + sendBeacon (duplicate POSTs) and
        # redirected after 140ms without ever reading the response, so
        # validation failures looked like successful shares.
        self.assertNotIn("sendBeacon", js)
        self.assertIn("if (!res.ok", js)


@override_settings(MEDIA_ROOT=TEMP_MEDIA)
class UploadValidationTests(TestCase):
    """Uploads are validated before they reach storage (Vercel-safe)."""

    def setUp(self):
        self.user = User.objects.create_user("uploader", password="test12345")
        self.subject = Subject.objects.create(
            owner=self.user, name="Uploads", class_level="G1"
        )
        self.topic = Topic.objects.create(subject=self.subject, name="T")
        self.client.force_login(self.user)

    def _post(self, name, content, **extra):
        data = {
            "file": SimpleUploadedFile(name, content),
            "topic": self.topic.pk,
        }
        data.update(extra)
        return self.client.post(reverse("material-list"), data)

    @override_settings(MAX_UPLOAD_BYTES=1024)
    def test_oversized_upload_rejected_with_readable_message(self):
        response = self._post("big.txt", b"x" * 2048)
        self.assertEqual(response.status_code, 400, response.content[:300])
        self.assertIn(b"too large", response.content.lower())
        self.assertEqual(Material.objects.count(), 0)

    def test_empty_upload_rejected(self):
        response = self._post("empty.txt", b"")
        self.assertEqual(response.status_code, 400)

    def test_unsupported_extension_rejected(self):
        response = self._post("evil.exe", b"MZ")
        self.assertEqual(response.status_code, 400, response.content[:300])
        self.assertIn(b"Unsupported", response.content)
        self.assertEqual(Material.objects.count(), 0)

    def test_indexing_failure_does_not_break_upload(self):
        # Indexing runs from a post_save signal inside the upload request;
        # on Vercel a failure there used to turn a saved file into a 500.
        # Uploads are now relayed to Google Drive (mocked here) and the
        # Material is registered cloud-backed.
        from contextlib import ExitStack

        account = CloudAccount.objects.create(
            user=self.user, provider_email="uploader@example.com"
        )
        account.set_refresh_token("fake-refresh")
        account.save(update_fields=["refresh_token_encrypted"])
        fake_drive = SimpleNamespace(
            upload_bytes_to_folder=lambda data, filename, folder_id, content_type=None: {
                "id": "drv-notes",
                "name": filename,
                "mimeType": "text/plain",
                "size": str(len(data)),
            }
        )
        with ExitStack() as stack:
            stack.enter_context(
                patch(
                    "materials.signals.MaterialTextIndex.objects.update_or_create",
                    side_effect=RuntimeError("db down"),
                )
            )
            stack.enter_context(
                patch("materials.views.drive_client_for", return_value=fake_drive)
            )
            stack.enter_context(
                patch("materials.views.ensure_topic_folder", return_value="folder1")
            )
            response = self._post("notes.txt", b"hello")
        self.assertEqual(response.status_code, 201, response.content[:300])
        self.assertEqual(Material.objects.count(), 1)
        material = Material.objects.get()
        self.assertEqual(material.storage_provider, "google_drive")
        self.assertEqual(material.external_file_id, "drv-notes")
        self.assertFalse(material.file)

    @override_settings(MAX_UPLOAD_BYTES=12345)
    def test_dashboard_exposes_upload_limit_to_js(self):
        response = self.client.get(reverse("dashboard"))
        self.assertContains(response, "window.MAX_UPLOAD_BYTES")
        self.assertContains(response, "12345")

    def test_viewer_lazy_loads_pdf_embeds(self):
        material = Material.objects.create(
            topic=self.topic,
            owner=self.user,
            title="Paper",
            file=SimpleUploadedFile("paper.pdf", b"%PDF-1.4 fake"),
            file_type="pdf",
        )
        response = self.client.get(reverse("subject-viewer", args=[self.subject.pk]))
        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        self.assertIn('data-src="/media/', content)
        self.assertIn('class="pdf-frame"', content)
        self.assertEqual(material.file_type, "pdf")


@override_settings(
    STORAGES={
        "default": {"BACKEND": "materials.storage.DatabaseStorage"},
        "staticfiles": {
            "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"
        },
    }
)
class ProtectedMediaServingTests(TestCase):
    """Media is streamed with safe inline/attachment headers on Vercel."""

    def setUp(self):
        self.user = User.objects.create_user("mediowner", password="test12345")
        self.subject = Subject.objects.create(
            owner=self.user, name="Media", class_level="G1"
        )
        self.topic = Topic.objects.create(subject=self.subject, name="T")

    def _serve(self, material):
        from django.test import RequestFactory

        from .views import protected_media

        request = RequestFactory().get(material.file.url)
        request.user = self.user
        return protected_media(request, material.file.name)

    def test_pdf_served_inline_for_viewer_embed(self):
        material = Material.objects.create(
            topic=self.topic,
            owner=self.user,
            title="Doc",
            file=SimpleUploadedFile("doc.pdf", b"%PDF-1.4 fake"),
            file_type="pdf",
        )
        response = self._serve(material)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/pdf")
        self.assertIn("inline", response["Content-Disposition"])
        self.assertEqual(response.headers.get("X-Content-Type-Options"), "nosniff")
        self.assertEqual(b"".join(response.streaming_content), b"%PDF-1.4 fake")

    def test_svg_forced_to_download_with_sandbox(self):
        material = Material.objects.create(
            topic=self.topic,
            owner=self.user,
            title="Pic",
            file=SimpleUploadedFile(
                "pic.svg", b'<svg xmlns="http://www.w3.org/2000/svg"><script>1</script></svg>'
            ),
            file_type="image",
        )
        response = self._serve(material)
        self.assertEqual(response.status_code, 200)
        self.assertIn("attachment", response["Content-Disposition"])
        self.assertEqual(response.headers.get("Content-Security-Policy"), "sandbox")

    def test_anonymous_cannot_fetch_avatar_media(self):
        # Avatars are shown to logged-in users in share lists; anonymous
        # requests must get a 404 (the documented intent) instead of the
        # file, which allowed avatar enumeration.
        from django.contrib.auth.models import AnonymousUser
        from django.core.files.base import ContentFile
        from django.http import Http404
        from django.test import RequestFactory

        from materials.storage import DatabaseStorage

        from .views import protected_media

        DatabaseStorage().save("avatars/me.png", ContentFile(b"png-bytes"))
        request = RequestFactory().get("/media/avatars/me.png")
        request.user = AnonymousUser()
        with self.assertRaises(Http404):
            protected_media(request, "avatars/me.png")

    def test_database_storage_url_quotes_filenames(self):
        from materials.storage import DatabaseStorage

        storage = DatabaseStorage()
        url = storage.url("materials/user_1/subject_2/my file (final).pdf")
        self.assertNotIn(" ", url)
        self.assertIn("my%20file", url)
        self.assertTrue(url.startswith("/media/"))


class _FakeImportResponse:
    def __init__(self, status_code=200, body=b"", headers=None):
        from requests.structures import CaseInsensitiveDict

        self.status_code = status_code
        self._body = body
        self.headers = CaseInsensitiveDict(headers or {})

    def iter_content(self, chunk_size=1):
        for i in range(0, len(self._body), chunk_size):
            yield self._body[i : i + chunk_size]

    def close(self):
        pass


PDF_BODY = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n%%EOF"


@override_settings(MEDIA_ROOT=TEMP_MEDIA)
class UrlImportTests(TestCase):
    """Importing documents from internet links (safe server-side fetch)."""

    def setUp(self):
        self.owner = User.objects.create_user("importowner", password="test12345")
        self.subject = Subject.objects.create(
            owner=self.owner, name="Imports", class_level="G1"
        )
        self.topic = Topic.objects.create(subject=self.subject, name="Links")
        self.client.force_login(self.owner)
        # Imports now forward into the owner's Google Drive (mocked): the
        # server downloads the link, then uploads to Drive and registers a
        # cloud-backed Material — nothing is stored locally.
        self.drive_uploads = []

        def _fake_upload(data, filename, folder_id, content_type=None):
            self.drive_uploads.append((filename, data, folder_id))
            return {
                "id": "drv-import",
                "name": filename,
                "mimeType": content_type or "application/pdf",
                "size": str(len(data)),
            }

        fake_drive = SimpleNamespace(upload_bytes_to_folder=_fake_upload)
        drive_patcher = patch(
            "materials.views.drive_client_for", return_value=fake_drive
        )
        drive_patcher.start()
        self.addCleanup(drive_patcher.stop)
        folder_patcher = patch(
            "materials.views.ensure_topic_folder", return_value="folder1"
        )
        folder_patcher.start()
        self.addCleanup(folder_patcher.stop)
        account = CloudAccount.objects.create(
            user=self.owner, provider_email="importer@example.com"
        )
        account.set_refresh_token("fake-refresh")
        account.save(update_fields=["refresh_token_encrypted"])

    def _post(self, url, **extra):
        data = {"url": url, "topic": self.topic.pk}
        data.update(extra)
        return self.client.post("/api/materials/from-url/", data)

    def test_ip_blocker_unit(self):
        from .url_import import _ip_is_blocked

        for ip in ["127.0.0.1", "::1", "10.0.0.5", "192.168.1.20", "172.16.5.5", "169.254.169.254", "0.0.0.0"]:
            self.assertTrue(_ip_is_blocked(ip), ip)
        for ip in ["8.8.8.8", "1.1.1.1"]:
            self.assertFalse(_ip_is_blocked(ip), ip)

    def test_import_pdf_from_link_creates_material(self):
        fake = _FakeImportResponse(body=PDF_BODY)
        with patch("materials.url_import._validate_host", lambda host, scheme: None), patch(
            "materials.url_import.requests.get", return_value=fake
        ) as mock_get:
            response = self._post("https://example.com/papers/waves.pdf")
        self.assertEqual(response.status_code, 201, response.content[:300])
        material = Material.objects.get()
        self.assertEqual(material.title, "waves")
        self.assertEqual(material.file_type, "pdf")
        # Bytes went to Google Drive (mocked) — nothing stored locally.
        self.assertEqual(material.storage_provider, "google_drive")
        self.assertEqual(material.external_file_id, "drv-import")
        self.assertFalse(material.file)
        self.assertEqual(self.drive_uploads, [("waves.pdf", PDF_BODY, "folder1")])
        # Streamed, manual redirects (each hop re-validated).
        self.assertTrue(mock_get.call_args.kwargs["stream"])
        self.assertFalse(mock_get.call_args.kwargs["allow_redirects"])
        # …and it shows up in the viewer like a normal upload.
        viewer = self.client.get(reverse("subject-viewer", args=[self.subject.pk]))
        self.assertContains(viewer, "waves")

    def test_import_uses_content_type_when_url_has_no_extension(self):
        fake = _FakeImportResponse(
            body=PDF_BODY, headers={"Content-Type": "application/pdf"}
        )
        with patch("materials.url_import._validate_host", lambda host, scheme: None), patch(
            "materials.url_import.requests.get", return_value=fake
        ):
            response = self._post("https://example.com/download?id=7")
        self.assertEqual(response.status_code, 201, response.content[:300])
        material = Material.objects.get()
        self.assertTrue(material.external_name.endswith("download.pdf"))

    def test_import_with_custom_title(self):
        fake = _FakeImportResponse(body=PDF_BODY)
        with patch("materials.url_import._validate_host", lambda host, scheme: None), patch(
            "materials.url_import.requests.get", return_value=fake
        ):
            response = self._post("https://example.com/x.pdf", title="My Paper")
        self.assertEqual(response.status_code, 201, response.content[:300])
        self.assertEqual(Material.objects.get().title, "My Paper")

    def test_private_local_and_bad_scheme_urls_blocked_without_fetch(self):
        bad_urls = [
            "http://127.0.0.1/report.pdf",
            "http://localhost/report.pdf",
            "http://[::1]/report.pdf",
            "http://10.11.12.13/report.pdf",
            "http://192.168.1.20/report.pdf",
            "http://172.16.5.5/report.pdf",
            "http://169.254.169.254/latest/meta-data",
            "ftp://example.com/report.pdf",
            "https://user:pass@example.com/report.pdf",
        ]
        with patch("materials.url_import.requests.get") as mock_get:
            for url in bad_urls:
                with self.subTest(url=url):
                    response = self._post(url)
                    self.assertEqual(response.status_code, 400, response.content[:200])
        mock_get.assert_not_called()
        self.assertEqual(Material.objects.count(), 0)

    def test_redirect_to_private_host_blocked(self):
        from .url_import import UrlImportError

        def fake_validate(host, scheme):
            if host in ("127.0.0.1", "localhost"):
                raise UrlImportError("blocked private host")

        redirect = _FakeImportResponse(
            status_code=302, headers={"Location": "http://127.0.0.1/secret.pdf"}
        )
        with patch("materials.url_import._validate_host", side_effect=fake_validate), patch(
            "materials.url_import.requests.get", return_value=redirect
        ) as mock_get:
            response = self._post("https://example.com/go")
        self.assertEqual(response.status_code, 400, response.content[:200])
        self.assertEqual(mock_get.call_count, 1)
        self.assertEqual(Material.objects.count(), 0)

    @override_settings(MAX_UPLOAD_BYTES=1024)
    def test_oversized_download_rejected(self):
        fake = _FakeImportResponse(body=b"%PDF-1.4\n" + b"x" * 3000)
        with patch("materials.url_import._validate_host", lambda host, scheme: None), patch(
            "materials.url_import.requests.get", return_value=fake
        ):
            response = self._post("https://example.com/big.pdf")
        self.assertEqual(response.status_code, 400, response.content[:300])
        self.assertIn(b"too large", response.content.lower())
        self.assertEqual(Material.objects.count(), 0)

    def test_unsupported_and_mismatched_content_rejected(self):
        exe = _FakeImportResponse(body=b"MZ\x90\x00 binary")
        with patch("materials.url_import._validate_host", lambda host, scheme: None), patch(
            "materials.url_import.requests.get", return_value=exe
        ):
            response = self._post("https://example.com/evil.exe")
        self.assertEqual(response.status_code, 400, response.content[:300])
        self.assertIn(b"Unsupported", response.content)

        html = _FakeImportResponse(body=b"<html><body>not found</body></html>")
        with patch("materials.url_import._validate_host", lambda host, scheme: None), patch(
            "materials.url_import.requests.get", return_value=html
        ):
            response = self._post("https://example.com/paper.pdf")
        self.assertEqual(response.status_code, 400, response.content[:300])
        self.assertIn(b"doesn't match", response.content)
        self.assertEqual(Material.objects.count(), 0)

    def test_http_error_and_timeout_are_friendly(self):
        import requests as http_requests

        forbidden = _FakeImportResponse(status_code=403, body=b"Forbidden")
        with patch("materials.url_import._validate_host", lambda host, scheme: None), patch(
            "materials.url_import.requests.get", return_value=forbidden
        ):
            response = self._post("https://example.com/papers/waves.pdf")
        self.assertEqual(response.status_code, 400, response.content[:300])
        self.assertIn(b"HTTP 403", response.content)

        with patch("materials.url_import._validate_host", lambda host, scheme: None), patch(
            "materials.url_import.requests.get",
            side_effect=http_requests.exceptions.ConnectTimeout("slow"),
        ):
            response = self._post("https://example.com/papers/waves.pdf")
        self.assertEqual(response.status_code, 400, response.content[:300])
        self.assertIn(b"Could not download", response.content)
        self.assertEqual(Material.objects.count(), 0)

    def test_import_into_other_users_topic_is_404(self):
        other = User.objects.create_user("importstranger", password="test12345")
        self.client.force_login(other)
        with patch("materials.url_import.requests.get") as mock_get:
            response = self._post("https://example.com/papers/waves.pdf")
        self.assertEqual(response.status_code, 404)
        mock_get.assert_not_called()

    def test_dashboard_has_url_import_form_and_js(self):
        from django.conf import settings as dj_settings
        from django.contrib.staticfiles import finders

        template = (dj_settings.BASE_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")
        self.assertIn("url-upload-form", template)
        self.assertIn('name="url"', template)
        with open(finders.find("js/dashboard.js"), encoding="utf-8") as handle:
            js = handle.read()
        self.assertIn("materials/from-url/", js)
        self.assertIn("uploadFromUrl", js)


class _FakeDriveResponse:
    def __init__(self, body=b"fake-drive-bytes", status_code=200, headers=None):
        self._body = body
        self.status_code = status_code
        self.headers = headers or {"Content-Type": "application/pdf"}

    def iter_content(self, chunk_size=1):
        for i in range(0, len(self._body), chunk_size):
            yield self._body[i : i + chunk_size]

    def close(self):
        pass


class _FakeDriveClient:
    """In-memory stand-in for GoogleDriveClient (records every call)."""

    def __init__(self):
        self.folders = {}
        self.permissions = []
        self.created_permissions = []
        self.deleted_permissions = []
        self.copies = []
        self.moves = []
        self.deleted_files = []
        self.metadata = {}
        self.upload_metadata = {}
        self.upload_size = 0
        self.upload_content_type = ""
        self.upload_chunks = []
        self.uploads = []
        self.exported = []
        self.downloads = []
        self.conversions = []

    def ensure_folder(self, name, parent_id=None):
        key = (parent_id, name)
        return self.folders.setdefault(key, f"folder:{parent_id}/{name}")

    def create_resumable_upload(self, metadata, size, content_type=None):
        self.upload_metadata = dict(metadata)
        self.upload_size = int(size)
        self.upload_content_type = content_type or ""
        return "https://www.googleapis.com/upload/drive/v3/files?upload_id=fake"

    def upload_chunk(self, session_uri, data, offset, total_size, content_type=None):
        self.upload_chunks.append((session_uri, offset, bytes(data)))
        next_offset = offset + len(data)
        if next_offset < total_size:
            return {"done": False, "metadata": {}, "next_offset": next_offset}
        meta = {
            "id": "drv-chunked",
            "name": self.upload_metadata.get("name", "upload.txt"),
            "mimeType": content_type or self.upload_content_type or "application/octet-stream",
            "size": str(total_size),
            "parents": list(self.upload_metadata.get("parents") or []),
        }
        self.metadata[meta["id"]] = meta
        return {"done": True, "metadata": meta, "next_offset": total_size}

    def get_metadata(self, file_id, fields=None):
        if file_id in self.metadata:
            return dict(self.metadata[file_id])
        # Unknown IDs are treated as existing folders so the folder-verifying
        # code paths behave like a healthy Drive by default; tests that need a
        # stale/trashed folder put an entry in self.metadata.
        return {
            "id": file_id,
            "name": file_id,
            "mimeType": "application/vnd.google-apps.folder",
            "parents": [],
        }

    def upload_bytes_to_folder(self, data, filename, folder_id, content_type=None):
        self.uploads.append((filename, folder_id, content_type, len(data)))
        return {
            "id": "drv-uploaded",
            "name": filename,
            "mimeType": content_type or "text/plain",
            "size": str(len(data)),
        }

    def export_file(self, file_id, mime_type="application/pdf"):
        self.exported.append((file_id, mime_type))
        return b"%PDF-1.4 exported"

    def upload_stream_to_folder(
        self, stream, size, filename, folder_id, content_type=None, convert_to=None
    ):
        data = stream.read() if hasattr(stream, "read") else b"".join(stream)
        if convert_to:
            self.conversions.append((filename, folder_id, content_type, convert_to))
            file_id = "drv-slides-temp"
        else:
            file_id = "drv-migrated"
        return {
            "id": file_id,
            "name": filename,
            "mimeType": convert_to or content_type or "text/plain",
            "size": str(len(data)),
        }

    def create_reader_permission(self, file_id, email):
        self.permissions.append((file_id, email))
        return "perm-1"

    def create_permission(self, file_id, perm_type="anyone", role="reader", email=None):
        self.created_permissions.append(
            {"file_id": file_id, "type": perm_type, "role": role, "email": email}
        )
        return {"id": "perm-drive-1"}

    def delete_permission(self, file_id, permission_id):
        self.deleted_permissions.append((file_id, permission_id))

    def copy_file(self, file_id, dest_folder_id, name=None):
        self.copies.append((file_id, dest_folder_id, name))
        source = self.metadata.get(file_id, {})
        return {
            "id": f"copy-{file_id}",
            "name": name or source.get("name") or "file",
            "mimeType": source.get("mimeType") or "text/plain",
            "size": source.get("size") or "4",
        }

    def move_file(self, file_id, dest_folder_id):
        self.moves.append((file_id, dest_folder_id))
        return {"id": file_id}

    def delete_file(self, file_id):
        self.deleted_files.append(file_id)

    def download_response(self, file_id, range_header=None):
        self.downloads.append(file_id)
        return _FakeDriveResponse()


@override_settings(MEDIA_ROOT=TEMP_MEDIA)
class GoogleDriveTests(TestCase):
    def setUp(self):
        self.sender = User.objects.create_user("gsender", password="test12345")
        self.receiver = User.objects.create_user("greceiver", password="test12345")
        self.sender_account = self._connect(self.sender, "sender@example.com")
        self.receiver_account = self._connect(self.receiver, "receiver@example.com")
        self.subject = Subject.objects.create(
            owner=self.sender, name="Physics", class_level="Grade 10"
        )
        self.topic = Topic.objects.create(subject=self.subject, name="Waves")
        self.material = Material.objects.create(
            topic=self.topic,
            owner=self.sender,
            title="Wave notes",
            file_type="doc",
            storage_provider="google_drive",
            external_file_id="src-1",
            external_name="notes.txt",
            external_mime_type="text/plain",
            external_size=4,
            cloud_account=self.sender_account,
        )
        self.fake = _FakeDriveClient()

    def _connect(self, user, email):
        account = CloudAccount.objects.create(user=user, provider_email=email)
        account.set_refresh_token(f"refresh-{email}")
        account.root_folder_id = "root1"
        account.main_folder_id = "main1"
        account.shared_folder_id = "shared1"
        account.save()
        return account

    def _patch_drive_everywhere(self):
        from contextlib import ExitStack

        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(
            patch("materials.views.drive_client_for", return_value=self.fake)
        )
        stack.enter_context(
            patch("materials.transfers.drive_client_for", return_value=self.fake)
        )
        stack.enter_context(
            patch("materials.google_drive.drive_client_for", return_value=self.fake)
        )
        stack.enter_context(
            patch("materials.material_files.drive_client_for", return_value=self.fake)
        )
        return stack

    def _cloud_slide(self, name="Lecture.pptx", file_id="slides-src"):
        return Material.objects.create(
            topic=self.topic,
            owner=self.sender,
            title="Lecture slides",
            file_type="slide",
            storage_provider="google_drive",
            external_file_id=file_id,
            external_name=name,
            external_mime_type=(
                "application/vnd.openxmlformats-officedocument.presentationml.presentation"
            ),
            external_size=1234,
            cloud_account=self.sender_account,
        )

    def test_refresh_token_encrypted_at_rest(self):
        raw = CloudAccount.objects.get(pk=self.sender_account.pk).refresh_token_encrypted
        self.assertNotIn("refresh-sender@example.com", raw)
        self.assertEqual(
            self.sender_account.get_refresh_token(), "refresh-sender@example.com"
        )

    def test_upload_session_requires_connection(self):
        lonely = User.objects.create_user("glonely", password="test12345")
        subject = Subject.objects.create(owner=lonely, name="S", class_level="G1")
        topic = Topic.objects.create(subject=subject, name="T")
        self.client.force_login(lonely)
        response = self.client.post(
            reverse("google-upload-session"),
            data=json_dumps(
                {"topic_id": topic.pk, "filename": "a.txt", "size": 10}
            ),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("Connect Google Drive", response.content.decode())

    def test_api_upload_requires_drive_connection(self):
        lonely = User.objects.create_user("glonely2", password="test12345")
        subject = Subject.objects.create(owner=lonely, name="S", class_level="G1")
        topic = Topic.objects.create(subject=subject, name="T")
        self.client.force_login(lonely)
        response = self.client.post(
            reverse("material-list"),
            {"file": SimpleUploadedFile("a.txt", b"hello"), "topic": topic.pk},
        )
        self.assertEqual(response.status_code, 400, response.content[:300])
        self.assertIn(b"Connect Google Drive", response.content)

    def test_upload_chunked_start_requires_connection(self):
        lonely = User.objects.create_user("gchunkstart", password="test12345")
        subject = Subject.objects.create(owner=lonely, name="S", class_level="G1")
        topic = Topic.objects.create(subject=subject, name="T")
        self.client.force_login(lonely)
        response = self.client.post(
            reverse("google-upload-chunked-start"),
            data=json_dumps(
                {"topic_id": topic.pk, "filename": "a.txt", "size": 10}
            ),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("Connect Google Drive", response.content.decode())
        self.assertFalse(DriveUploadSession.objects.exists())

    def test_chunked_upload_relays_chunks_and_registers_material(self):
        self._patch_drive_everywhere()
        chunk_unit = 256 * 1024
        total = 2 * chunk_unit + 100
        with patch("materials.views.ensure_topic_folder", return_value="folder1"):
            self.client.force_login(self.sender)
            start = self.client.post(
                reverse("google-upload-chunked-start"),
                data=json_dumps(
                    {
                        "topic_id": self.topic.pk,
                        "filename": "big-lecture.pdf",
                        "size": total,
                        "mime_type": "application/pdf",
                    }
                ),
                content_type="application/json",
            )
            self.assertEqual(start.status_code, 200, start.content[:300])
            start_data = start.json()
            session_id = start_data["session_id"]
            self.assertEqual(start_data["next_offset"], 0)
            self.assertGreater(start_data["chunk_size"], chunk_unit)

            session = DriveUploadSession.objects.get(pk=session_id)
            self.assertEqual(session.user, self.sender)
            self.assertEqual(session.topic, self.topic)
            self.assertEqual(session.size, total)
            self.assertEqual(session.next_offset, 0)
            self.assertNotIn("upload_id=fake", session.upload_uri_encrypted)
            self.assertIn(
                "upload_id=fake", session.get_upload_uri()
            )

            chunks = [
                (0, b"a" * chunk_unit),
                (chunk_unit, b"b" * chunk_unit),
                (2 * chunk_unit, b"c" * 100),
            ]
            expected_offsets = []
            for offset, data in chunks:
                response = self.client.post(
                    reverse("google-upload-chunk", args=[session_id])
                    + f"?offset={offset}",
                    data=data,
                    content_type="application/octet-stream",
                )
                self.assertEqual(response.status_code, 200, response.content[:300])
                body = response.json()
                expected_offsets.append(offset)
                self.assertEqual(body["next_offset"], offset + len(data))
                if offset + len(data) == total:
                    self.assertTrue(body["done"])
                    self.assertEqual(body["file_id"], "drv-chunked")

            self.assertEqual(
                [item[1] for item in self.fake.upload_chunks], expected_offsets
            )
            self.assertEqual(
                [len(item[2]) for item in self.fake.upload_chunks],
                [chunk_unit, chunk_unit, 100],
            )
            session.refresh_from_db()
            self.assertEqual(session.next_offset, total)
            self.assertEqual(session.file_id, "drv-chunked")
            self.assertIsNotNone(session.completed_at)

            complete = self.client.post(
                reverse("google-upload-complete"),
                data=json_dumps(
                    {
                        "topic_id": self.topic.pk,
                        "file_id": "drv-chunked",
                        "title": "Big lecture",
                    }
                ),
                content_type="application/json",
            )
        self.assertEqual(complete.status_code, 201, complete.content[:300])
        material = Material.objects.get(external_file_id="drv-chunked")
        self.assertEqual(material.title, "Big lecture")
        self.assertEqual(material.storage_provider, "google_drive")
        self.assertEqual(material.external_size, total)
        self.assertFalse(material.file)

    def test_chunked_upload_is_owner_scoped_and_recovers_offset(self):
        self._patch_drive_everywhere()
        with patch("materials.views.ensure_topic_folder", return_value="folder1"):
            self.client.force_login(self.sender)
            start = self.client.post(
                reverse("google-upload-chunked-start"),
                data=json_dumps(
                    {
                        "topic_id": self.topic.pk,
                        "filename": "notes.pdf",
                        "size": 600000,
                    }
                ),
                content_type="application/json",
            )
        session_id = start.json()["session_id"]

        self.client.force_login(self.receiver)
        response = self.client.post(
            reverse("google-upload-chunk", args=[session_id]) + "?offset=0",
            data=b"x" * 10,
            content_type="application/octet-stream",
        )
        self.assertEqual(response.status_code, 404)
        self.assertEqual(self.fake.upload_chunks, [])

        # A stale client offset is corrected to the server's committed offset
        # without forwarding misaligned bytes.
        self.client.force_login(self.sender)
        response = self.client.post(
            reverse("google-upload-chunk", args=[session_id]) + "?offset=999",
            data=b"x" * 10,
            content_type="application/octet-stream",
        )
        self.assertEqual(response.status_code, 200, response.content[:300])
        self.assertFalse(response.json()["done"])
        self.assertEqual(response.json()["next_offset"], 0)
        self.assertEqual(self.fake.upload_chunks, [])

        # A non-final chunk that isn't 256 KiB aligned is rejected.
        response = self.client.post(
            reverse("google-upload-chunk", args=[session_id]) + "?offset=0",
            data=b"x" * 100,
            content_type="application/octet-stream",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("256 KiB", response.json()["error"])
        self.assertEqual(self.fake.upload_chunks, [])

    def test_chunked_upload_surfaces_drive_error(self):
        from .google_drive import GoogleDriveError

        self._patch_drive_everywhere()
        with patch("materials.views.ensure_topic_folder", return_value="folder1"):
            self.client.force_login(self.sender)
            start = self.client.post(
                reverse("google-upload-chunked-start"),
                data=json_dumps(
                    {
                        "topic_id": self.topic.pk,
                        "filename": "notes.pdf",
                        "size": 10,
                    }
                ),
                content_type="application/json",
            )
        session_id = start.json()["session_id"]
        with patch.object(
            self.fake,
            "upload_chunk",
            side_effect=GoogleDriveError(
                "Your Google Drive storage is full. Free up space and try again."
            ),
        ):
            response = self.client.post(
                reverse("google-upload-chunk", args=[session_id]) + "?offset=0",
                data=b"0123456789",
                content_type="application/octet-stream",
            )
        self.assertEqual(response.status_code, 502)
        self.assertIn("storage is full", response.json()["error"])
        session = DriveUploadSession.objects.get(pk=session_id)
        self.assertEqual(session.next_offset, 0)
        self.assertEqual(session.file_id, "")

    def test_drive_upload_chunk_sends_byte_range_and_parses_resume(self):
        from .google_drive import GoogleDriveClient

        client = GoogleDriveClient(self.sender_account)
        resume = SimpleNamespace(
            status_code=308, headers={"Range": "bytes=0-262143"}
        )
        with patch(
            "materials.google_drive.requests.put", return_value=resume
        ) as put:
            result = client.upload_chunk(
                "https://www.googleapis.com/upload/drive/v3/files?upload_id=x",
                b"x" * 262144,
                0,
                524288,
                "application/pdf",
            )
        self.assertFalse(result["done"])
        self.assertEqual(result["next_offset"], 262144)
        headers = put.call_args.kwargs["headers"]
        self.assertEqual(headers["Content-Range"], "bytes 0-262143/524288")
        self.assertEqual(headers["Content-Length"], "262144")
        self.assertEqual(headers["Content-Type"], "application/pdf")

    def test_drive_export_file_requests_pdf_export(self):
        from .google_drive import GoogleDriveClient

        client = GoogleDriveClient(self.sender_account)
        response = SimpleNamespace(
            status_code=200, content=b"%PDF-1.4 exported", headers={}
        )
        with patch.object(
            self.sender_account, "get_access_token", return_value="tok"
        ), patch(
            "materials.google_drive.requests.request", return_value=response
        ) as request:
            data = client.export_file("doc-1")
        self.assertEqual(data, b"%PDF-1.4 exported")
        method, url = request.call_args.args
        self.assertEqual(method, "GET")
        self.assertTrue(url.endswith("/files/doc-1/export"))
        self.assertEqual(
            request.call_args.kwargs["params"], {"mimeType": "application/pdf"}
        )

    def test_drive_stream_upload_conversion_sends_target_mime_type(self):
        from .google_drive import GoogleDriveClient

        client = GoogleDriveClient(self.sender_account)
        created = {}
        session_response = SimpleNamespace(
            status_code=200,
            headers={"Location": "https://upload.example/session"},
            content=b"",
        )
        put_response = SimpleNamespace(
            status_code=200,
            json=lambda: {
                "id": "slides-temp",
                "name": "Deck",
                "mimeType": "application/vnd.google-apps.presentation",
            },
            content=b"{}",
        )

        def fake_request(method, url, **kwargs):
            created["method"] = method
            created["url"] = url
            created["json"] = kwargs.get("json")
            created["headers"] = kwargs.get("headers")
            return session_response

        source_mime = (
            "application/vnd.openxmlformats-officedocument.presentationml.presentation"
        )
        with patch.object(
            self.sender_account, "get_access_token", return_value="tok"
        ), patch(
            "materials.google_drive.requests.request", side_effect=fake_request
        ), patch(
            "materials.google_drive.requests.put", return_value=put_response
        ) as put:
            meta = client.upload_stream_to_folder(
                iter([b"pptx-bytes"]),
                10,
                "Deck.pptx",
                "folder1",
                content_type=source_mime,
                convert_to="application/vnd.google-apps.presentation",
            )
        self.assertEqual(meta["id"], "slides-temp")
        self.assertEqual(created["method"], "POST")
        self.assertIn("uploadType=resumable", created["url"])
        self.assertEqual(
            created["json"]["mimeType"], "application/vnd.google-apps.presentation"
        )
        self.assertEqual(created["json"]["parents"], ["folder1"])
        self.assertEqual(
            created["headers"]["X-Upload-Content-Type"], source_mime
        )
        self.assertTrue(put.called)
        self.assertEqual(put.call_args.kwargs["headers"]["Content-Type"], source_mime)

    def test_viewer_converts_cloud_slide_to_pdf_via_drive(self):
        self.material.delete()
        slide = self._cloud_slide()
        self._patch_drive_everywhere()
        self.client.force_login(self.sender)
        with patch(
            "materials.google_drive.ensure_topic_folder", return_value="folder1"
        ), patch("materials.signals.index_material"):
            first = self.client.get(
                reverse("subject-viewer", args=[self.subject.pk])
            )
            second = self.client.get(
                reverse("subject-viewer", args=[self.subject.pk])
            )
        self.assertEqual(first.status_code, 200, first.content[:300])
        content = first.content.decode()
        self.assertIn('class="pdf-frame"', content)
        self.assertIn(
            f"/materials/{slide.pk}/stream/?kind=converted", content
        )
        self.assertNotIn("can't be previewed", content)
        self.assertEqual(
            self.fake.conversions,
            [
                (
                    "Lecture.pptx",
                    "folder1",
                    "application/vnd.openxmlformats-officedocument."
                    "presentationml.presentation",
                    "application/vnd.google-apps.presentation",
                )
            ],
        )
        self.assertEqual(self.fake.downloads, ["slides-src"])
        self.assertEqual(
            self.fake.exported, [("drv-slides-temp", "application/pdf")]
        )
        self.assertEqual(
            self.fake.uploads,
            [
                (
                    "Lecture.pdf",
                    "folder1",
                    "application/pdf",
                    len(b"%PDF-1.4 exported"),
                )
            ],
        )
        self.assertIn("drv-slides-temp", self.fake.deleted_files)
        slide.refresh_from_db()
        self.assertEqual(slide.converted_external_file_id, "drv-uploaded")
        self.assertEqual(slide.converted_external_name, "Lecture.pdf")
        # The saved converted PDF is reused on later views.
        self.assertEqual(second.status_code, 200)
        self.assertEqual(len(self.fake.conversions), 1)
        self.assertEqual(len(self.fake.uploads), 1)
        self.assertEqual(len(self.fake.exported), 1)

    def test_viewer_survives_slide_conversion_failure_and_cleans_temp(self):
        from .google_drive import GoogleDriveError

        self.material.delete()
        slide = self._cloud_slide(name="Broken.odp", file_id="slides-broken")
        self._patch_drive_everywhere()
        self.client.force_login(self.sender)
        with patch(
            "materials.google_drive.ensure_topic_folder", return_value="folder1"
        ), patch.object(
            self.fake,
            "export_file",
            side_effect=GoogleDriveError("Google Drive export failed."),
        ):
            response = self.client.get(
                reverse("material-viewer", args=[slide.pk])
            )
        self.assertEqual(response.status_code, 200, response.content[:300])
        self.assertNotIn(b'class="pdf-frame"', response.content)
        self.assertIn(b"can't be previewed", response.content)
        self.assertIn("drv-slides-temp", self.fake.deleted_files)
        self.assertEqual(self.fake.uploads, [])
        slide.refresh_from_db()
        self.assertEqual(slide.converted_external_file_id, "")
        self.assertFalse(slide.has_converted_pdf)

    def test_viewer_exports_native_google_slides_directly(self):
        self.material.delete()
        slide = Material.objects.create(
            topic=self.topic,
            owner=self.sender,
            title="Google Slides deck",
            file_type="slide",
            storage_provider="google_drive",
            external_file_id="gslides-1",
            external_name="Deck",
            external_mime_type="application/vnd.google-apps.presentation",
            cloud_account=self.sender_account,
        )
        self._patch_drive_everywhere()
        self.client.force_login(self.sender)
        with patch(
            "materials.google_drive.ensure_topic_folder", return_value="folder1"
        ), patch("materials.signals.index_material"):
            response = self.client.get(
                reverse("material-viewer", args=[slide.pk])
            )
        self.assertEqual(response.status_code, 200, response.content[:300])
        self.assertIn(b'class="pdf-frame"', response.content)
        self.assertEqual(self.fake.conversions, [])
        self.assertEqual(self.fake.downloads, [])
        self.assertEqual(
            self.fake.exported, [("gslides-1", "application/pdf")]
        )
        self.assertEqual(self.fake.deleted_files, [])
        self.assertEqual(
            self.fake.uploads,
            [("Deck.pdf", "folder1", "application/pdf", 17)],
        )
        slide.refresh_from_db()
        self.assertEqual(slide.converted_external_file_id, "drv-uploaded")
        self.assertEqual(slide.converted_external_name, "Deck.pdf")

    def test_upload_complete_converts_slide_to_pdf(self):
        self.fake.metadata["drv-slide"] = {
            "id": "drv-slide",
            "name": "Week 1.pptx",
            "mimeType": (
                "application/vnd.openxmlformats-officedocument."
                "presentationml.presentation"
            ),
            "size": "1234",
            "parents": ["folder1"],
        }
        self._patch_drive_everywhere()
        self.client.force_login(self.sender)
        with patch(
            "materials.views.ensure_topic_folder", return_value="folder1"
        ), patch(
            "materials.google_drive.ensure_topic_folder", return_value="folder1"
        ), patch("materials.signals.index_material"):
            response = self.client.post(
                reverse("google-upload-complete"),
                data=json_dumps(
                    {
                        "topic_id": self.topic.pk,
                        "file_id": "drv-slide",
                        "title": "Week 1",
                    }
                ),
                content_type="application/json",
            )
        self.assertEqual(response.status_code, 201, response.content[:300])
        material = Material.objects.get(external_file_id="drv-slide")
        self.assertEqual(material.file_type, "slide")
        self.assertEqual(material.converted_external_file_id, "drv-uploaded")
        self.assertEqual(material.converted_external_name, "Week 1.pdf")
        self.assertEqual(
            self.fake.conversions,
            [
                (
                    "Week 1.pptx",
                    "folder1",
                    (
                        "application/vnd.openxmlformats-officedocument."
                        "presentationml.presentation"
                    ),
                    "application/vnd.google-apps.presentation",
                )
            ],
        )
        self.assertEqual(self.fake.downloads, ["drv-slide"])
        self.assertEqual(self.fake.exported, [("drv-slides-temp", "application/pdf")])
        self.assertEqual(self.fake.deleted_files, ["drv-slides-temp"])
        self.assertEqual(
            self.fake.uploads,
            [("Week 1.pdf", "folder1", "application/pdf", 17)],
        )

    def test_google_import_converts_copied_slide_to_pdf(self):
        self.fake.metadata["picked-slide"] = {
            "id": "picked-slide",
            "name": "Unit 2.odp",
            "mimeType": "application/vnd.oasis.opendocument.presentation",
            "size": "2048",
            "parents": ["elsewhere"],
        }
        self._patch_drive_everywhere()
        self.client.force_login(self.sender)
        with patch(
            "materials.views.ensure_topic_folder", return_value="folder1"
        ), patch(
            "materials.google_drive.ensure_topic_folder", return_value="folder1"
        ), patch("materials.signals.index_material"):
            response = self.client.post(
                reverse("google-import"),
                data=json_dumps(
                    {
                        "topic_id": self.topic.pk,
                        "file_ids": ["picked-slide"],
                    }
                ),
                content_type="application/json",
            )
        self.assertEqual(response.status_code, 201, response.content[:300])
        material = Material.objects.get(external_file_id="copy-picked-slide")
        self.assertEqual(material.file_type, "slide")
        self.assertEqual(material.converted_external_file_id, "drv-uploaded")
        self.assertEqual(material.converted_external_name, "Unit 2.pdf")
        self.assertEqual(
            self.fake.conversions,
            [
                (
                    "Unit 2.odp",
                    "folder1",
                    "application/vnd.oasis.opendocument.presentation",
                    "application/vnd.google-apps.presentation",
                )
            ],
        )
        self.assertEqual(self.fake.downloads, ["copy-picked-slide"])
        self.assertEqual(self.fake.exported, [("drv-slides-temp", "application/pdf")])
        self.assertEqual(self.fake.deleted_files, ["drv-slides-temp"])
        self.assertEqual(
            self.fake.uploads,
            [("Unit 2.pdf", "folder1", "application/pdf", 17)],
        )

    def test_shared_recipient_does_not_convert_sender_slide(self):
        self.material.delete()
        slide = self._cloud_slide()
        share = SharedAccess.objects.create(
            shared_by=self.sender, shared_with=self.receiver, material=slide
        )
        self._patch_drive_everywhere()
        self.client.force_login(self.receiver)
        response = self.client.get(reverse("shared-open", args=[share.pk]))
        self.assertEqual(response.status_code, 200, response.content[:300])
        self.assertIn(b"can't be previewed", response.content)
        self.assertEqual(self.fake.downloads, [])
        self.assertEqual(self.fake.conversions, [])
        self.assertEqual(self.fake.uploads, [])
        self.assertEqual(self.fake.exported, [])
        slide.refresh_from_db()
        self.assertEqual(slide.converted_external_file_id, "")

    def test_upload_complete_creates_cloud_material(self):
        self.fake.metadata["drv-9"] = {
            "id": "drv-9",
            "name": "lecture.txt",
            "mimeType": "text/plain",
            "size": "12",
            "parents": ["folder1"],
        }
        self._patch_drive_everywhere()
        with patch("materials.views.ensure_topic_folder", return_value="folder1"):
            self.client.force_login(self.sender)
            response = self.client.post(
                reverse("google-upload-complete"),
                data=json_dumps(
                    {"topic_id": self.topic.pk, "file_id": "drv-9", "title": "Lecture"}
                ),
                content_type="application/json",
            )
        self.assertEqual(response.status_code, 201, response.content[:300])
        material = Material.objects.get(external_file_id="drv-9")
        self.assertEqual(material.title, "Lecture")
        self.assertEqual(material.storage_provider, "google_drive")
        self.assertEqual(material.external_name, "lecture.txt")
        self.assertFalse(material.file)

    def test_upload_complete_rejects_file_outside_topic_folder(self):
        # A client may only register the file the resumable session created
        # inside its topic folder — never an arbitrary Drive file ID.
        self.fake.metadata["drv-outside"] = {
            "id": "drv-outside", "name": "lecture.txt",
            "mimeType": "text/plain", "size": "12", "parents": ["elsewhere"],
        }
        self._patch_drive_everywhere()
        with patch("materials.views.ensure_topic_folder", return_value="folder1"):
            self.client.force_login(self.sender)
            response = self.client.post(
                reverse("google-upload-complete"),
                data=json_dumps({"topic_id": self.topic.pk, "file_id": "drv-outside"}),
                content_type="application/json",
            )
        self.assertEqual(response.status_code, 400, response.content[:300])
        self.assertFalse(Material.objects.filter(external_file_id="drv-outside").exists())
        self.assertEqual(self.fake.moves, [])

    def test_google_picker_token_requires_connection(self):
        lonely = User.objects.create_user("gpickertoken", password="test12345")
        self.client.force_login(lonely)
        response = self.client.post(reverse("google-picker-token"))
        self.assertEqual(response.status_code, 400)
        self.assertIn("Connect Google Drive", response.json()["error"])

    def test_google_picker_token_returns_server_token_without_caching(self):
        self.client.force_login(self.sender)
        with patch(
            "materials.google_drive.get_access_token_for_account",
            return_value="ya-picker-token",
        ):
            response = self.client.post(reverse("google-picker-token"))
        self.assertEqual(response.status_code, 200, response.content[:300])
        self.assertEqual(response.json(), {"access_token": "ya-picker-token"})
        self.assertEqual(response["Cache-Control"], "no-store")

    def test_google_picker_token_surfaces_refresh_error(self):
        from .google_drive import GoogleDriveError

        self.client.force_login(self.sender)
        with patch(
            "materials.google_drive.get_access_token_for_account",
            side_effect=GoogleDriveError(
                "Your Google Drive connection expired or was revoked. "
                "Reconnect it from your profile."
            ),
        ):
            response = self.client.post(reverse("google-picker-token"))
        self.assertEqual(response.status_code, 400)
        self.assertIn("expired", response.json()["error"])

    def test_dashboard_import_uses_server_picker_token_not_gsi(self):
        from django.contrib.staticfiles import finders

        self.client.force_login(self.sender)
        page = self.client.get(reverse("dashboard"))
        self.assertContains(page, "js/dashboard.js?v=45")
        self.assertNotContains(page, "accounts.google.com/gsi/client")
        # Google Picker validates restricted keys against the embedding
        # page's Referer; Django's default same-origin header breaks it.
        self.assertEqual(
            page["Referrer-Policy"], "strict-origin-when-cross-origin"
        )
        with open(finders.find("js/dashboard.js"), encoding="utf-8") as handle:
            js = handle.read()
        self.assertIn("/cloud/google/picker-token/", js)
        self.assertNotIn("initTokenClient", js)
        self.assertIn(".setOrigin(window.location.origin)", js)
        self.assertIn("startsWith(\"AIza\")", js)

    def test_google_picker_config_format_diagnostics(self):
        from .google_drive import (
            picker_api_key_format_valid,
            picker_app_id_format_valid,
            picker_config_issues,
        )

        with override_settings(
            GOOGLE_PICKER_API_KEY='"AIzaSyValidKeyValue"',
            GOOGLE_PICKER_APP_ID="123456789012",
        ):
            self.assertTrue(picker_api_key_format_valid())
            self.assertTrue(picker_app_id_format_valid())
            self.assertEqual(picker_config_issues(), [])

        with override_settings(
            GOOGLE_PICKER_API_KEY="1234-oauth-client.apps.googleusercontent.com",
            GOOGLE_PICKER_APP_ID="client-id-not-number",
        ):
            self.assertFalse(picker_api_key_format_valid())
            self.assertFalse(picker_app_id_format_valid())
            issues = picker_config_issues()
            self.assertEqual(len(issues), 2)
            self.assertIn("AIza", issues[0])
            self.assertIn("project number", issues[1])

        response = self.client.get(reverse("health"))
        health = response.json()
        self.assertIn("google_picker_api_key_format_valid", health)
        self.assertIn("google_picker_app_id_format_valid", health)
        self.assertEqual(
            health["referrer_policy"], "strict-origin-when-cross-origin"
        )
        # Never leak configured values through diagnostics.
        self.assertNotIn("AIza", response.content.decode())

    def test_google_import_copies_picked_file_for_same_account(self):
        self.fake.metadata["picked-1"] = {
            "id": "picked-1",
            "name": "waves.pdf",
            "mimeType": "application/pdf",
            "size": "2048",
            "parents": ["elsewhere"],
        }
        self._patch_drive_everywhere()
        self.client.force_login(self.sender)
        with patch("materials.views.ensure_topic_folder", return_value="folder1"):
            response = self.client.post(
                reverse("google-import"),
                data=json_dumps(
                    {"topic_id": self.topic.pk, "file_ids": ["picked-1"]}
                ),
                content_type="application/json",
            )
        self.assertEqual(response.status_code, 201, response.content[:300])
        body = response.json()
        self.assertEqual(body["errors"], [])
        self.assertEqual(len(body["created"]), 1)
        # Same-account import copies directly; no self-share permission dance.
        self.assertEqual(self.fake.copies, [("picked-1", "folder1", "waves.pdf")])
        self.assertEqual(self.fake.permissions, [])
        material = Material.objects.get(external_file_id="copy-picked-1")
        self.assertEqual(material.external_name, "waves.pdf")
        self.assertEqual(material.external_mime_type, "application/pdf")
        self.assertEqual(material.storage_provider, "google_drive")
        self.assertEqual(material.topic, self.topic)
        self.assertEqual(material.owner, self.sender)
        self.assertEqual(material.title, "waves")

    def test_google_import_exports_google_doc_to_pdf(self):
        self.fake.metadata["doc-1"] = {
            "id": "doc-1",
            "name": "Chapter 1.2 Notes",
            "mimeType": "application/vnd.google-apps.document",
            "parents": ["elsewhere"],
        }
        self._patch_drive_everywhere()
        self.client.force_login(self.sender)
        with patch("materials.views.ensure_topic_folder", return_value="folder1"):
            response = self.client.post(
                reverse("google-import"),
                data=json_dumps({"topic_id": self.topic.pk, "file_ids": ["doc-1"]}),
                content_type="application/json",
            )
        self.assertEqual(response.status_code, 201, response.content[:300])
        self.assertEqual(self.fake.exported, [("doc-1", "application/pdf")])
        self.assertEqual(
            self.fake.uploads,
            [("Chapter 1.2 Notes.pdf", "folder1", "application/pdf", 17)],
        )
        material = Material.objects.get(external_file_id="drv-uploaded")
        self.assertEqual(material.external_name, "Chapter 1.2 Notes.pdf")
        self.assertEqual(material.file_type, "pdf")
        self.assertEqual(material.title, "Chapter 1.2 Notes")
        self.assertEqual(material.storage_provider, "google_drive")
        self.assertFalse(material.file)

    def test_google_import_resolves_shortcut_to_google_doc(self):
        self.fake.metadata["shortcut-1"] = {
            "id": "shortcut-1",
            "name": "Shortcut to notes",
            "mimeType": "application/vnd.google-apps.shortcut",
            "shortcutDetails": {"targetId": "doc-1"},
        }
        self.fake.metadata["doc-1"] = {
            "id": "doc-1",
            "name": "Shared notes",
            "mimeType": "application/vnd.google-apps.document",
        }
        self._patch_drive_everywhere()
        self.client.force_login(self.sender)
        with patch("materials.views.ensure_topic_folder", return_value="folder1"):
            response = self.client.post(
                reverse("google-import"),
                data=json_dumps(
                    {"topic_id": self.topic.pk, "file_ids": ["shortcut-1"]}
                ),
                content_type="application/json",
            )
        self.assertEqual(response.status_code, 201, response.content[:300])
        self.assertEqual(self.fake.exported, [("doc-1", "application/pdf")])
        material = Material.objects.get(external_file_id="drv-uploaded")
        self.assertEqual(material.external_name, "Shared notes.pdf")

    def test_google_import_reports_trashed_and_unsupported_native_files(self):
        self.fake.metadata["form-1"] = {
            "id": "form-1",
            "name": "Quiz form",
            "mimeType": "application/vnd.google-apps.form",
        }
        self.fake.metadata["trash-1"] = {
            "id": "trash-1",
            "name": "Old notes.pdf",
            "mimeType": "application/pdf",
            "size": "10",
            "trashed": True,
        }
        self._patch_drive_everywhere()
        self.client.force_login(self.sender)
        with patch("materials.views.ensure_topic_folder", return_value="folder1"):
            response = self.client.post(
                reverse("google-import"),
                data=json_dumps(
                    {
                        "topic_id": self.topic.pk,
                        "file_ids": ["form-1", "trash-1"],
                    }
                ),
                content_type="application/json",
            )
        self.assertEqual(response.status_code, 400, response.content[:300])
        body = response.json()
        self.assertEqual(body["created"], [])
        joined = " | ".join(body["errors"])
        self.assertIn("Google Forms", joined)
        self.assertIn("trash", joined)
        self.assertEqual(self.fake.copies, [])
        self.assertEqual(self.fake.exported, [])

    def test_google_import_rejects_other_users_topic(self):
        self._patch_drive_everywhere()
        self.client.force_login(self.receiver)
        response = self.client.post(
            reverse("google-import"),
            data=json_dumps(
                {"topic_id": self.topic.pk, "file_ids": ["picked-1"]}
            ),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 404)
        self.assertEqual(self.fake.copies, [])

    def test_oauth_callback_without_session_state_is_rejected(self):
        user = User.objects.create_user("gstate", password="test12345")
        self.client.force_login(user)
        with patch("materials.views.exchange_code") as exchange:
            response = self.client.get(
                reverse("google-callback") + "?code=abc&state=whatever"
            )
        self.assertEqual(response.status_code, 302)
        exchange.assert_not_called()
        self.assertFalse(CloudAccount.objects.filter(user=user).exists())

    def test_drive_share_anyone_link_and_revoke(self):
        self.fake.metadata["src-1"] = {
            "id": "src-1", "name": "notes.txt", "mimeType": "text/plain",
            "size": "4", "parents": ["folder1"],
            "webViewLink": "https://drive.google.com/file/d/src-1/view",
        }
        self._patch_drive_everywhere()
        self.client.force_login(self.sender)
        response = self.client.post(
            reverse("material-drive-share", args=[self.material.pk]),
            {"anyone": "1", "role": "reader"},
        )
        self.assertEqual(response.status_code, 302, response.content[:300])
        self.material.refresh_from_db()
        self.assertEqual(self.material.drive_permission_id, "perm-drive-1")
        self.assertEqual(
            self.material.drive_web_view_link,
            "https://drive.google.com/file/d/src-1/view",
        )
        self.assertEqual(
            self.fake.created_permissions,
            [{"file_id": "src-1", "type": "anyone", "role": "reader", "email": None}],
        )
        response = self.client.post(
            reverse("material-drive-share-revoke", args=[self.material.pk]), {}
        )
        self.assertEqual(response.status_code, 302)
        self.material.refresh_from_db()
        self.assertEqual(self.material.drive_permission_id, "")
        self.assertEqual(self.material.drive_web_view_link, "")
        self.assertIn(("src-1", "perm-drive-1"), self.fake.deleted_permissions)

    def test_drive_share_email_and_non_owner_forbidden(self):
        self._patch_drive_everywhere()
        self.client.force_login(self.sender)
        response = self.client.post(
            reverse("material-drive-share", args=[self.material.pk]),
            {"email": "friend@example.com", "role": "writer"},
        )
        self.assertEqual(response.status_code, 302, response.content[:300])
        self.assertEqual(self.fake.created_permissions[0]["type"], "user")
        self.assertEqual(self.fake.created_permissions[0]["email"], "friend@example.com")
        self.client.force_login(self.receiver)
        response = self.client.post(
            reverse("material-drive-share", args=[self.material.pk]),
            {"anyone": "1"},
        )
        self.assertEqual(response.status_code, 404)

    def test_password_share_copies_nothing_until_unlocked(self):
        from .transfers import process_queued_transfers, queue_share_for_transfer

        self._patch_drive_everywhere()
        share = SharedAccess(
            shared_by=self.sender, shared_with=self.receiver, material=self.material
        )
        share.set_password("secret123")
        share.group_title = "Waves batch"
        share.save()
        queue_share_for_transfer(share)
        share.refresh_from_db()
        self.assertEqual(share.transfer_status, "pending_password")
        # Processing now must not touch Drive at all.
        process_queued_transfers(self.receiver)
        self.assertEqual(self.fake.copies, [])
        self.assertEqual(self.fake.permissions, [])

        self.client.force_login(self.receiver)
        self.client.post(
            reverse("shared-unlock", args=[share.pk]), {"password": "secret123"}
        )
        share.refresh_from_db()
        self.assertEqual(share.transfer_status, "queued")

        process_queued_transfers(self.receiver)
        share.refresh_from_db()
        self.assertEqual(share.transfer_status, "transferred")
        self.assertEqual(share.transferred_file_id, "copy-src-1")
        self.assertEqual(len(self.fake.copies), 1)
        # Temporary reader permission was granted to the receiver, then removed.
        self.assertEqual(
            self.fake.permissions, [("src-1", "receiver@example.com")]
        )
        self.assertEqual(self.fake.deleted_permissions, [("src-1", "perm-1")])

    def test_no_password_share_queues_immediately(self):
        from .transfers import queue_share_for_transfer

        share = SharedAccess.objects.create(
            shared_by=self.sender, shared_with=self.receiver, material=self.material
        )
        queue_share_for_transfer(share)
        share.refresh_from_db()
        self.assertEqual(share.transfer_status, "queued")

    def test_pending_connection_queues_on_connect(self):
        from .transfers import queue_pending_connection_transfers, queue_share_for_transfer

        outsider = User.objects.create_user("goutsider", password="test12345")
        share = SharedAccess.objects.create(
            shared_by=self.sender, shared_with=outsider, material=self.material
        )
        queue_share_for_transfer(share)
        share.refresh_from_db()
        self.assertEqual(share.transfer_status, "pending_connection")

        self._connect(outsider, "outsider@example.com")
        queue_pending_connection_transfers(outsider)
        share.refresh_from_db()
        self.assertEqual(share.transfer_status, "queued")

    def test_material_stream_permissions(self):
        self._patch_drive_everywhere()
        url = reverse("material-stream", args=[self.material.pk])
        self.client.force_login(self.sender)
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(b"".join(response.streaming_content), b"fake-drive-bytes")

        stranger = User.objects.create_user("gstranger", password="test12345")
        self.client.force_login(stranger)
        self.assertEqual(self.client.get(url).status_code, 404)

        share = SharedAccess(
            shared_by=self.sender, shared_with=self.receiver, material=self.material
        )
        share.set_password("secret123")
        share.save()
        self.client.force_login(self.receiver)
        self.assertEqual(self.client.get(url).status_code, 404)
        self.client.post(
            reverse("shared-unlock", args=[share.pk]), {"password": "secret123"}
        )
        self.assertEqual(self.client.get(url).status_code, 200)

    def test_save_to_main_moves_transferred_copy(self):
        dest_subject = Subject.objects.create(
            owner=self.receiver, name="Mine", class_level="Grade 10"
        )
        dest_topic = Topic.objects.create(subject=dest_subject, name="Inbox")
        share = SharedAccess.objects.create(
            shared_by=self.sender,
            shared_with=self.receiver,
            material=self.material,
            transfer_status="transferred",
            transferred_file_id="copy-src-1",
            transfer_account=self.receiver_account,
        )
        self._patch_drive_everywhere()
        with patch("materials.views.ensure_topic_folder", return_value="dest-folder"):
            self.client.force_login(self.receiver)
            response = self.client.post(
                reverse("shared-combine"),
                {
                    "material_ids": str(self.material.pk),
                    "destination": "existing",
                    "topic_id": str(dest_topic.pk),
                },
            )
        self.assertEqual(response.status_code, 302, response.content[:300])
        self.assertEqual(self.fake.moves, [("copy-src-1", "dest-folder")])
        saved = Material.objects.get(topic=dest_topic)
        self.assertEqual(saved.external_file_id, "copy-src-1")
        self.assertEqual(saved.owner, self.receiver)
        share.refresh_from_db()
        self.assertEqual(share.transfer_status, "saved_to_main")

    def test_oauth_callback_creates_account_and_folders(self):
        user = User.objects.create_user("gnewbie", password="test12345")
        self.client.force_login(user)
        fake = _FakeDriveClient()
        session = self.client.session
        session["google_oauth"] = {"state": "whatever", "flow": "connect", "next": ""}
        session.save()
        with patch(
            "materials.views.exchange_code",
            return_value={
                "access_token": "ya-token",
                "refresh_token": "rt-123",
                "scope": "openid email drive.file",
            },
        ), patch(
            "materials.views.fetch_userinfo",
            return_value={"email": "newbie@example.com", "sub": "sub-1"},
        ), patch(
            "materials.google_drive.drive_client_for", return_value=fake
        ):
            response = self.client.get(
                reverse("google-callback") + "?code=abc&state=whatever"
            )
        self.assertEqual(response.status_code, 302)
        account = CloudAccount.objects.get(user=user)
        self.assertEqual(account.provider_email, "newbie@example.com")
        self.assertEqual(account.get_refresh_token(), "rt-123")
        self.assertTrue(account.main_folder_id)
        self.assertTrue(account.shared_folder_id)

    def test_dashboard_profile_and_viewer_show_drive_ui(self):
        self.client.force_login(self.sender)
        dashboard = self.client.get(reverse("dashboard"))
        self.assertContains(dashboard, ">Upload</button>")
        self.assertNotContains(dashboard, "Upload to Drive")
        self.assertContains(dashboard, "Import from Google Drive")
        self.assertContains(dashboard, "GOOGLE_DRIVE_CONNECTED = true")
        profile = self.client.get(reverse("profile"))
        self.assertContains(profile, "sender@example.com")
        self.assertContains(profile, "Disconnect Google Drive")
        viewer = self.client.get(reverse("subject-viewer", args=[self.subject.pk]))
        self.assertContains(viewer, "/stream/?kind=file")
        self.assertContains(viewer, "Wave notes")

    def test_connect_option_visible_even_when_server_not_configured(self):
        # Regression: the Connect button used to be hidden behind an
        # "isn't configured" badge when GOOGLE_DRIVE_* env vars were unset,
        # leaving users with no visible way to connect.
        lonely = User.objects.create_user("gnoenv", password="test12345")
        self.client.force_login(lonely)
        with override_settings(
            GOOGLE_DRIVE_CLIENT_ID="", GOOGLE_DRIVE_CLIENT_SECRET=""
        ):
            dashboard = self.client.get(reverse("dashboard"))
            self.assertContains(dashboard, "Connect Google Drive")
            self.assertContains(dashboard, "/integrations/google/connect/")
            profile = self.client.get(reverse("profile"))
            self.assertContains(profile, "Connect Google Drive")
            self.assertContains(profile, "/integrations/google/connect/")
            # Clicking through explains the missing server setup.
            response = self.client.get(reverse("google-connect"))
            self.assertRedirects(response, reverse("profile"))

    def test_db_app_config_lets_any_user_connect(self):
        # With credentials saved in the DB (admin setup page) and NO env
        # vars, every user sees a working Connect option with the DB client.
        config = GoogleDriveAppConfig.get_solo()
        config.client_id = "db-client-id"
        config.set_client_secret("db-secret")
        config.picker_api_key = "db-picker-key"
        config.picker_app_id = "123456789012"
        config.save()
        lonely = User.objects.create_user("ganyuser", password="test12345")
        self.client.force_login(lonely)
        with override_settings(
            GOOGLE_DRIVE_CLIENT_ID="", GOOGLE_DRIVE_CLIENT_SECRET="",
            GOOGLE_PICKER_API_KEY="", GOOGLE_PICKER_APP_ID="",
        ):
            from .google_drive import google_configured

            self.assertTrue(google_configured())
            dashboard = self.client.get(reverse("dashboard"))
            self.assertContains(dashboard, "GOOGLE_CLIENT_ID")
            self.assertContains(dashboard, 'GOOGLE_PICKER_APP_ID = "123456789012"')
            self.assertNotContains(dashboard, "Server setup needed")

    def test_google_setup_page_is_staff_only_and_encrypts_secret(self):
        admin = User.objects.create_superuser(
            "gadmin", password="test12345"
        )
        self.client.force_login(self.receiver)
        self.assertEqual(
            self.client.get(reverse("google-setup")).status_code, 403
        )
        self.client.force_login(admin)
        response = self.client.post(
            reverse("google-setup"),
            {
                "client_id": "setup-client-id",
                "client_secret": "setup-secret-value",
                "picker_api_key": "setup-picker-key",
                "picker_app_id": "987654321012",
            },
        )
        self.assertEqual(response.status_code, 302)
        config = GoogleDriveAppConfig.get_solo()
        self.assertEqual(config.client_id, "setup-client-id")
        self.assertEqual(config.picker_app_id, "987654321012")
        self.assertNotIn("setup-secret-value", config.client_secret_encrypted)
        self.assertEqual(config.get_client_secret(), "setup-secret-value")
        # Blank secret on the next save keeps the stored one.
        self.client.post(
            reverse("google-setup"),
            {
                "client_id": "setup-client-id",
                "client_secret": "",
                "picker_api_key": "setup-picker-key",
                "picker_app_id": "987654321012",
            },
        )
        config.refresh_from_db()
        self.assertEqual(config.get_client_secret(), "setup-secret-value")

    def test_stale_drive_folder_is_recreated(self):
        from .google_drive import FOLDER_MIME, ensure_subject_folder

        subject = Subject.objects.create(
            owner=self.sender, name="Stale", class_level="G1"
        )
        subject.google_folder_id = "deleted-folder"
        subject.save(update_fields=["google_folder_id"])
        self.fake.metadata["deleted-folder"] = {
            "id": "deleted-folder",
            "mimeType": FOLDER_MIME,
            "trashed": True,
        }
        with patch("materials.google_drive.drive_client_for", return_value=self.fake):
            folder_id = ensure_subject_folder(subject)
        self.assertNotEqual(folder_id, "deleted-folder")
        subject.refresh_from_db()
        self.assertEqual(subject.google_folder_id, folder_id)
        self.assertTrue(folder_id)

    def test_migration_moves_local_file_to_drive(self):
        from .transfers import migrate_local_materials

        local = Material.objects.create(
            topic=self.topic,
            owner=self.sender,
            title="Old local",
            file=SimpleUploadedFile("old.txt", b"old-bytes"),
            file_type="doc",
        )
        self._patch_drive_everywhere()
        with patch("materials.transfers.ensure_topic_folder", return_value="folder1"):
            migrated, failed = migrate_local_materials(self.sender)
        self.assertEqual((migrated, failed), (1, 0))
        local.refresh_from_db()
        self.assertEqual(local.storage_provider, "google_drive")
        self.assertEqual(local.external_file_id, "drv-migrated")
        self.assertFalse(local.file)


class GoogleLoginTests(TestCase):
    """Login with Google: signs the user in AND connects their Drive."""

    def setUp(self):
        self.fake = _FakeDriveClient()

    def _callback(self, userinfo):
        session = self.client.session
        session["google_oauth"] = {"state": "x", "flow": "login", "next": ""}
        session.save()
        tokens = {
            "access_token": "ya-token",
            "refresh_token": "rt-login",
            "scope": "openid email profile drive.file",
        }
        with patch(
            "materials.views.exchange_code", return_value=tokens
        ), patch(
            "materials.views.fetch_userinfo", return_value=userinfo
        ), patch(
            "materials.google_drive.drive_client_for", return_value=self.fake
        ):
            return self.client.get(
                reverse("google-login-callback") + "?code=abc&state=x"
            )

    def test_first_google_login_creates_user_and_connects_drive(self):
        response = self._callback(
            {
                "sub": "g-sub-1",
                "email": "New.Person@Example.com",
                "email_verified": True,
            }
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, reverse("dashboard"))
        user = User.objects.get()
        self.assertEqual(user.username, "new.person")
        self.assertEqual(user.email.lower(), "new.person@example.com")
        self.assertFalse(user.has_usable_password())
        account = CloudAccount.objects.get(user=user)
        self.assertEqual(account.provider_account_id, "g-sub-1")
        self.assertEqual(account.get_refresh_token(), "rt-login")
        self.assertTrue(account.main_folder_id)
        self.assertTrue(account.shared_folder_id)
        # Session is authenticated as the new user.
        self.assertEqual(
            int(self.client.session["_auth_user_id"]), user.pk
        )

    def test_returning_google_user_logs_into_same_account(self):
        info = {
            "sub": "g-sub-2",
            "email": "returning@example.com",
            "email_verified": True,
        }
        self._callback(info)
        first_pk = User.objects.get().pk
        self.client.logout()
        self._callback(info)
        self.assertEqual(User.objects.count(), 1)
        self.assertEqual(int(self.client.session["_auth_user_id"]), first_pk)

    def test_verified_email_links_existing_password_account(self):
        existing = User.objects.create_user(
            "person", email="person@example.com", password="test12345"
        )
        self._callback(
            {
                "sub": "g-sub-3",
                "email": "person@example.com",
                "email_verified": True,
            }
        )
        self.assertEqual(int(self.client.session["_auth_user_id"]), existing.pk)
        account = CloudAccount.objects.get(user=existing)
        self.assertEqual(account.provider_account_id, "g-sub-3")
        # Password login still works for the linked account.
        self.assertTrue(existing.has_usable_password())

    def test_unverified_email_cannot_create_login(self):
        response = self._callback(
            {
                "sub": "g-sub-4",
                "email": "unverified@example.com",
                "email_verified": False,
            }
        )
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("login"), response.url)
        self.assertEqual(User.objects.count(), 0)
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_google_buttons_on_login_and_register_pages(self):
        login = self.client.get(reverse("login"))
        self.assertContains(login, "Continue with Google")
        self.assertContains(login, "/integrations/google/login/")
        register = self.client.get(reverse("register"))
        self.assertContains(register, "Sign up with Google")

    def test_google_login_when_unconfigured_redirects_to_login(self):
        GoogleDriveAppConfig.objects.all().delete()
        with override_settings(
            GOOGLE_DRIVE_CLIENT_ID="", GOOGLE_DRIVE_CLIENT_SECRET=""
        ):
            response = self.client.get(reverse("google-login"))
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("login"), response.url)

    def _configure_app(self):
        config = GoogleDriveAppConfig.get_solo()
        config.client_id = "test-client-id"
        config.set_client_secret("test-secret")
        config.save()
        return config

    def _redirect_uri_param(self, response):
        from urllib.parse import parse_qs, urlparse

        query = parse_qs(urlparse(response.url).query)
        return query["redirect_uri"][0]

    def test_connect_and_login_share_one_redirect_uri(self):
        # A single authorized URI in Google Cloud covers both flows, which
        # removes the most common redirect_uri_mismatch failure.
        self._configure_app()
        login = self.client.get(reverse("google-login"))
        self.assertEqual(
            self._redirect_uri_param(login),
            "http://testserver" + reverse("google-callback"),
        )
        user = User.objects.create_user("guri", password="test12345")
        self.client.force_login(user)
        connect = self.client.get(reverse("google-connect"))
        self.assertEqual(
            self._redirect_uri_param(connect),
            "http://testserver" + reverse("google-callback"),
        )

    def test_exchange_code_surfaces_google_error_codes(self):
        from .google_drive import GoogleDriveError, exchange_code

        with patch(
            "materials.google_drive.requests.post",
            return_value=FakeResponse(
                status_code=400, json_data={"error": "redirect_uri_mismatch"}
            ),
        ):
            with self.assertRaises(GoogleDriveError) as ctx:
                exchange_code("code", "http://testserver/integrations/google/callback/")
        self.assertIn("redirect URI", str(ctx.exception))
        self.assertIn("Credentials", str(ctx.exception))

    def test_sized_stream_reports_length_for_requests(self):
        from .google_drive import _SizedStream

        stream = _SizedStream(iter([b"ab", b"cd"]), 4)
        self.assertEqual(len(stream), 4)
        self.assertEqual(b"".join(stream), b"abcd")

    def test_google_account_cannot_be_linked_to_two_users(self):
        from .google_drive import GoogleDriveError
        from .views import _link_google_account

        first = User.objects.create_user("linkfirst", password="test12345")
        second = User.objects.create_user("linksecond", password="test12345")
        CloudAccount.objects.create(user=first, provider_account_id="G-SAME")
        with self.assertRaises(GoogleDriveError) as ctx:
            _link_google_account(
                second,
                {"access_token": "t", "refresh_token": "r"},
                {"sub": "G-SAME", "email": "same@example.com"},
            )
        self.assertIn("already connected", str(ctx.exception))
        self.assertFalse(CloudAccount.objects.filter(user=second).exists())


class MaterialMoveTests(TestCase):
    """Dragging a document to another topic of the same subject."""

    def setUp(self):
        self.owner = User.objects.create_user("moveowner", password="test12345")
        self.stranger = User.objects.create_user("movestranger", password="test12345")
        self.subject = Subject.objects.create(
            owner=self.owner, name="Physics", class_level="G1"
        )
        self.other_subject = Subject.objects.create(
            owner=self.owner, name="Chemistry", class_level="G1"
        )
        self.topic_a = Topic.objects.create(subject=self.subject, name="Waves")
        self.topic_b = Topic.objects.create(subject=self.subject, name="Optics")
        self.other_topic = Topic.objects.create(
            subject=self.other_subject, name="Atoms"
        )
        self.account = CloudAccount.objects.create(
            user=self.owner, provider_email="move@example.com"
        )
        self.cloud_doc = Material.objects.create(
            topic=self.topic_a,
            owner=self.owner,
            title="Wave notes",
            file_type="doc",
            storage_provider="google_drive",
            external_file_id="file-1",
            external_name="notes.docx",
            converted_external_file_id="conv-1",
            converted_external_name="notes.pdf",
            cloud_account=self.account,
        )
        self.client.force_login(self.owner)
        self.fake = _FakeDriveClient()

    def _patch_move(self, material="file-1"):
        return self.client.patch(
            f"/api/materials/{self.cloud_doc.pk}/",
            data=json.dumps({"topic": material.pk if hasattr(material, "pk") else material}),
            content_type="application/json",
        )

    def test_move_between_topics_moves_drive_files_and_updates_db(self):
        with patch(
            "materials.views.drive_client_for", return_value=self.fake
        ), patch("materials.views.ensure_topic_folder", return_value="dest-folder"):
            response = self._patch_move(self.topic_b)
        self.assertEqual(response.status_code, 200, response.content[:300])
        self.cloud_doc.refresh_from_db()
        self.assertEqual(self.cloud_doc.topic_id, self.topic_b.id)
        self.assertEqual(
            self.fake.moves,
            [("file-1", "dest-folder"), ("conv-1", "dest-folder")],
        )

    def test_local_material_move_does_not_touch_drive(self):
        local_doc = Material.objects.create(
            topic=self.topic_a,
            owner=self.owner,
            title="Legacy notes",
            file_type="doc",
        )
        with patch("materials.views.drive_client_for") as drive:
            response = self.client.patch(
                f"/api/materials/{local_doc.pk}/",
                data=json.dumps({"topic": self.topic_b.pk}),
                content_type="application/json",
            )
        self.assertEqual(response.status_code, 200, response.content[:300])
        local_doc.refresh_from_db()
        self.assertEqual(local_doc.topic_id, self.topic_b.id)
        drive.assert_not_called()

    def test_move_to_topic_in_another_subject_is_rejected(self):
        response = self._patch_move(self.other_topic)
        self.assertEqual(response.status_code, 400)
        self.cloud_doc.refresh_from_db()
        self.assertEqual(self.cloud_doc.topic_id, self.topic_a.id)
        self.assertEqual(self.fake.moves, [])
        self.assertIn("same subject", response.content.decode())

    def test_move_to_another_users_topic_is_forbidden(self):
        stranger = User.objects.create_user("movetaker", password="test12345")
        stranger_subject = Subject.objects.create(
            owner=stranger, name="Intruder", class_level="G1"
        )
        stranger_topic = Topic.objects.create(
            subject=stranger_subject, name="Taken"
        )
        response = self._patch_move(stranger_topic)
        self.assertEqual(response.status_code, 403)
        self.cloud_doc.refresh_from_db()
        self.assertEqual(self.cloud_doc.topic_id, self.topic_a.id)

    def test_drive_failure_leaves_material_in_original_topic(self):
        def fail_move(file_id, folder_id):
            raise RuntimeError("Drive unavailable")

        fake = SimpleNamespace(move_file=fail_move)
        with patch(
            "materials.views.drive_client_for", return_value=fake
        ), patch("materials.views.ensure_topic_folder", return_value="dest-folder"):
            response = self._patch_move(self.topic_b)
        self.assertEqual(response.status_code, 400)
        self.cloud_doc.refresh_from_db()
        self.assertEqual(self.cloud_doc.topic_id, self.topic_a.id)


class TopicRenameTests(TestCase):
    """Editing a topic title from the subject page (PATCH /api/topics/<id>/)."""

    def setUp(self):
        self.owner = User.objects.create_user("topicrenameowner", password="test12345")
        self.stranger = User.objects.create_user("topicrenamestranger", password="test12345")
        self.subject = Subject.objects.create(
            owner=self.owner, name="Biology", class_level="G1"
        )
        self.topic = Topic.objects.create(subject=self.subject, name="Cells")
        self.other_topic = Topic.objects.create(subject=self.subject, name="Genes")
        self.client.force_login(self.owner)

    def _patch(self, name, topic_id=None, client=None):
        target = self.topic if topic_id is None else topic_id
        target_id = target.pk if hasattr(target, "pk") else target
        return (client or self.client).patch(
            f"/api/topics/{target_id}/",
            data=json.dumps({"name": name}),
            content_type="application/json",
        )

    def test_owner_can_rename_topic_title(self):
        response = self._patch("Cell Division")
        self.assertEqual(response.status_code, 200, response.content[:300])
        self.assertEqual(response.json()["name"], "Cell Division")
        self.topic.refresh_from_db()
        self.assertEqual(self.topic.name, "Cell Division")
        listed = self.client.get("/api/topics/").json()
        names = {item["id"]: item["name"] for item in listed}
        self.assertEqual(names[self.topic.id], "Cell Division")

    def test_rename_rejects_blank_duplicate_or_oversized_title(self):
        for bad in ("   ", "Genes", "x" * 201):
            response = self._patch(bad)
            self.assertEqual(
                response.status_code, 400, f"{bad!r}: {response.content[:300]}"
            )
        self.topic.refresh_from_db()
        self.assertEqual(self.topic.name, "Cells")

    def test_rename_rejects_other_users_topic_and_subject(self):
        stranger_subject = Subject.objects.create(
            owner=self.stranger, name="Private", class_level="G1"
        )
        stranger_topic = Topic.objects.create(subject=stranger_subject, name="Hidden")
        response = self._patch("Hijacked", topic_id=stranger_topic)
        self.assertEqual(response.status_code, 404)
        stranger_topic.refresh_from_db()
        self.assertEqual(stranger_topic.name, "Hidden")
        response = self.client.patch(
            f"/api/topics/{self.topic.id}/",
            data=json.dumps({"name": "Moved", "subject": stranger_subject.id}),
            content_type="application/json",
        )
        self.assertIn(response.status_code, (400, 403))
        self.topic.refresh_from_db()
        self.assertEqual(self.topic.name, "Cells")
        self.assertEqual(self.topic.subject_id, self.subject.id)

    def test_rename_updates_drive_folder_name_when_present(self):
        CloudAccount.objects.create(
            user=self.owner, provider_email="topicrename@example.com"
        )
        self.topic.google_folder_id = "topic-folder-1"
        self.topic.save(update_fields=["google_folder_id"])
        renamed = []
        fake = SimpleNamespace(
            rename_file=lambda file_id, name: renamed.append((file_id, name))
        )
        with patch("materials.views.drive_client_for", return_value=fake):
            response = self._patch("Cell Division")
        self.assertEqual(response.status_code, 200, response.content[:300])
        self.assertEqual(renamed, [("topic-folder-1", "Cell Division")])


class SubjectReorderTests(TestCase):
    """Subjects can be dragged into a custom dashboard order."""

    def setUp(self):
        self.user = User.objects.create_user("orderuser", password="test12345")
        self.other = User.objects.create_user("otherorder", password="test12345")
        self.alpha = Subject.objects.create(
            owner=self.user, name="Alpha", class_level="G1"
        )
        self.beta = Subject.objects.create(
            owner=self.user, name="Beta", class_level="G1"
        )
        self.gamma = Subject.objects.create(
            owner=self.user, name="Gamma", class_level="G1"
        )
        self.foreign = Subject.objects.create(
            owner=self.other, name="Foreign", class_level="G1"
        )
        self.client.force_login(self.user)

    def _reorder(self, order):
        return self.client.post(
            "/api/subjects/reorder/",
            data=json.dumps({"order": order}),
            content_type="application/json",
        )

    def test_reorder_persists_order_for_api_and_dashboard(self):
        ids = [self.gamma.id, self.beta.id, self.alpha.id]
        response = self._reorder(ids)
        self.assertEqual(response.status_code, 200, response.content[:300])
        for position, subject in enumerate([self.gamma, self.beta, self.alpha]):
            subject.refresh_from_db()
            self.assertEqual(subject.order, position)
        listed = self.client.get("/api/subjects/").json()
        self.assertEqual([item["id"] for item in listed], ids)
        page = self.client.get(reverse("dashboard"))
        content = page.content.decode()
        self.assertLess(content.index("Gamma"), content.index("Beta"))
        self.assertLess(content.index("Beta"), content.index("Alpha"))

    def test_new_subject_is_appended_after_custom_order(self):
        self._reorder([self.gamma.id, self.beta.id, self.alpha.id])
        response = self.client.post(
            "/api/subjects/",
            data=json.dumps({"name": "Delta", "class_level": "G1"}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 201, response.content[:300])
        created = Subject.objects.get(owner=self.user, name="Delta")
        self.assertEqual(created.order, 3)
        listed = self.client.get("/api/subjects/").json()
        self.assertEqual(listed[-1]["id"], created.id)

    def test_reorder_rejects_incomplete_duplicate_or_foreign_ids(self):
        original = {s.id: s.order for s in [self.alpha, self.beta, self.gamma]}
        bad_orders = [
            [self.alpha.id, self.beta.id],
            [self.alpha.id, self.alpha.id, self.beta.id],
            [self.alpha.id, self.beta.id, self.foreign.id],
            [self.alpha.id, self.beta.id, self.gamma.id, self.foreign.id],
        ]
        for order in bad_orders:
            response = self._reorder(order)
            self.assertEqual(response.status_code, 400, response.content[:300])
        response = self.client.post(
            "/api/subjects/reorder/",
            data=json.dumps({"order": "nope"}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)
        for subject in [self.alpha, self.beta, self.gamma]:
            subject.refresh_from_db()
            self.assertEqual(subject.order, original[subject.id])
        self.foreign.refresh_from_db()
        self.assertEqual(self.foreign.order, 0)


class MaterialReorderTests(TestCase):
    """Reordering documents inside one topic and appending moved documents."""

    def setUp(self):
        self.owner = User.objects.create_user("matorderowner", password="test12345")
        self.stranger = User.objects.create_user(
            "matorderstranger", password="test12345"
        )
        self.subject = Subject.objects.create(
            owner=self.owner, name="Biology", class_level="G1"
        )
        self.topic = Topic.objects.create(subject=self.subject, name="Cells")
        self.other_topic = Topic.objects.create(subject=self.subject, name="Genes")
        self.first = Material.objects.create(
            topic=self.topic, owner=self.owner, title="First", file_type="doc"
        )
        self.second = Material.objects.create(
            topic=self.topic, owner=self.owner, title="Second", file_type="doc"
        )
        self.third = Material.objects.create(
            topic=self.topic, owner=self.owner, title="Third", file_type="doc"
        )
        self.other_doc = Material.objects.create(
            topic=self.other_topic,
            owner=self.owner,
            title="Other topic doc",
            file_type="doc",
        )
        self.stranger_subject = Subject.objects.create(
            owner=self.stranger, name="Intruder", class_level="G1"
        )
        self.stranger_topic = Topic.objects.create(
            subject=self.stranger_subject, name="Secret"
        )
        self.stranger_doc = Material.objects.create(
            topic=self.stranger_topic,
            owner=self.stranger,
            title="Secret doc",
            file_type="doc",
        )
        self.client.force_login(self.owner)

    def _reorder(self, order, topic=None):
        return self.client.post(
            "/api/materials/reorder/",
            data=json.dumps(
                {
                    "topic": self.topic.id if topic is None else topic,
                    "order": order,
                }
            ),
            content_type="application/json",
        )

    def test_new_materials_get_sequential_orders_per_topic(self):
        self.assertEqual(
            [m.order for m in [self.first, self.second, self.third]], [0, 1, 2]
        )
        self.assertEqual(self.other_doc.order, 0)
        self.assertEqual(self.stranger_doc.order, 0)

    def test_reorder_persists_order_for_api_and_topic_viewer(self):
        ids = [self.third.id, self.first.id, self.second.id]
        response = self._reorder(ids)
        self.assertEqual(response.status_code, 200, response.content[:300])
        self.assertEqual(response.json(), {"topic": self.topic.id, "order": ids})
        for position, material in enumerate([self.third, self.first, self.second]):
            material.refresh_from_db()
            self.assertEqual(material.order, position)
        listed = self.client.get(f"/api/materials/?topic={self.topic.id}").json()
        self.assertEqual([item["id"] for item in listed], ids)
        self.assertEqual([item["order"] for item in listed], [0, 1, 2])
        page = self.client.get(reverse("topic-viewer", args=[self.topic.id]))
        content = page.content.decode()
        self.assertLess(content.index("Third"), content.index("First"))
        self.assertLess(content.index("First"), content.index("Second"))

    def test_new_and_moved_material_append_to_destination_order(self):
        self._reorder([self.third.id, self.first.id, self.second.id])
        fourth = Material.objects.create(
            topic=self.topic, owner=self.owner, title="Fourth", file_type="doc"
        )
        self.assertEqual(fourth.order, 3)
        listed = self.client.get(f"/api/materials/?topic={self.topic.id}").json()
        self.assertEqual(
            [item["id"] for item in listed],
            [self.third.id, self.first.id, self.second.id, fourth.id],
        )
        response = self.client.patch(
            f"/api/materials/{self.first.id}/",
            data=json.dumps({"topic": self.other_topic.id}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200, response.content[:300])
        self.first.refresh_from_db()
        self.assertEqual(self.first.topic_id, self.other_topic.id)
        self.assertEqual(self.first.order, 1)
        destination = self.client.get(
            f"/api/materials/?topic={self.other_topic.id}"
        ).json()
        self.assertEqual(
            [item["id"] for item in destination],
            [self.other_doc.id, self.first.id],
        )
        source = self.client.get(f"/api/materials/?topic={self.topic.id}").json()
        self.assertEqual(
            [item["id"] for item in source],
            [self.third.id, self.second.id, fourth.id],
        )

    def test_reorder_rejects_incomplete_duplicate_or_foreign_orders(self):
        original = {
            material.id: material.order
            for material in [self.first, self.second, self.third]
        }
        bad_orders = [
            [self.first.id, self.second.id],
            [self.first.id, self.first.id, self.second.id],
            [
                self.first.id,
                self.second.id,
                self.third.id,
                self.other_doc.id,
            ],
            [
                self.first.id,
                self.second.id,
                self.third.id,
                self.stranger_doc.id,
            ],
        ]
        for order in bad_orders:
            response = self._reorder(order)
            self.assertEqual(response.status_code, 400, response.content[:300])
        for payload in [
            {"topic": self.topic.id, "order": "nope"},
            {"topic": "bad", "order": [self.first.id]},
        ]:
            response = self.client.post(
                "/api/materials/reorder/",
                data=json.dumps(payload),
                content_type="application/json",
            )
            self.assertEqual(response.status_code, 400, response.content[:300])
        for material in [self.first, self.second, self.third]:
            material.refresh_from_db()
            self.assertEqual(material.order, original[material.id])

    def test_reorder_only_allows_own_topic(self):
        response = self._reorder(
            [self.stranger_doc.id], topic=self.stranger_topic.id
        )
        self.assertEqual(response.status_code, 404, response.content[:300])
        self.stranger_doc.refresh_from_db()
        self.assertEqual(self.stranger_doc.order, 0)
        response = self._reorder(
            [self.first.id, self.second.id, self.third.id], topic=999999
        )
        self.assertEqual(response.status_code, 404, response.content[:300])

    def test_order_cannot_be_patched_directly(self):
        response = self.client.patch(
            f"/api/materials/{self.first.id}/",
            data=json.dumps({"order": 99}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200, response.content[:300])
        self.first.refresh_from_db()
        self.assertEqual(self.first.order, 0)


