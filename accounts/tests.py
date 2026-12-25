from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse


class AccountSecurityTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("bob", password="oldpass12345")
        self.client.force_login(self.user)

    def test_profile_page_shows_single_security_form(self):
        response = self.client.get(reverse("profile"))
        self.assertContains(response, 'name="full_name"')
        self.assertContains(response, 'name="username"')
        self.assertContains(response, 'name="old_password"')
        self.assertContains(response, 'name="new_password1"')
        self.assertContains(response, 'name="new_password2"')
        self.assertContains(response, 'class="btn btn-primary security-save"')
        # Name and username share one form; password keeps its own form.
        self.assertContains(response, 'action="%s"' % reverse("save-profile-settings"))
        self.assertContains(response, 'action="%s"' % reverse("change-password"))
        self.assertNotContains(response, 'action="%s"' % reverse("change-username"))
        # Password fields must be togglable via eye button (handled by JS globally)
        self.assertContains(response, 'password_toggle.js')

    def test_profile_page_groups_settings_into_collapsible_sidebar_panels(self):
        response = self.client.get(reverse("profile"))
        self.assertContains(response, 'class="profile-layout profile-settings"')
        self.assertContains(response, "data-profile-settings")
        self.assertContains(response, 'id="profile-sidebar-toggle"')
        self.assertContains(response, 'class="card profile-sidebar"')
        self.assertContains(response, 'class="profile-sidebar-nav"')
        for panel in ("personal", "security", "drive", "account"):
            self.assertContains(response, f'data-profile-panel="{panel}"')
            self.assertContains(response, f'data-profile-tab="{panel}"')
        self.assertContains(
            response,
            'class="card profile-section profile-panel profile-details-section is-active"',
        )
        self.assertContains(
            response, 'class="card profile-section security-section profile-panel"'
        )
        self.assertContains(
            response, 'class="card profile-section drive-section profile-panel"'
        )
        self.assertContains(
            response, 'class="card profile-section profile-side profile-panel"'
        )
        self.assertContains(response, 'class="profile-field-grid"')
        self.assertContains(response, 'class="profile-password-grid"')
        # One save action for personal info, plus password/account controls.
        self.assertContains(response, "Save changes")
        self.assertContains(response, "Update password")
        self.assertContains(response, "Log out")
        # Redundant per-field save buttons and the back link stay removed.
        self.assertNotContains(response, "Save full name")
        self.assertNotContains(response, "Save username")
        self.assertNotContains(response, "Back to dashboard")

    def test_save_profile_settings_updates_name_and_username_together(self):
        response = self.client.post(
            reverse("save-profile-settings"),
            {"full_name": "Robert Smith", "username": "robert"},
        )
        self.assertRedirects(response, reverse("profile"))
        self.user.refresh_from_db()
        self.user.profile.refresh_from_db()
        self.assertEqual(self.user.username, "robert")
        self.assertEqual(self.user.profile.full_name, "Robert Smith")

    def test_save_profile_settings_keeps_personal_panel_on_error(self):
        response = self.client.post(
            reverse("save-profile-settings"),
            {"full_name": "Robert Smith", "username": "not ok!"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'data-default-panel="personal"')
        self.user.refresh_from_db()
        self.assertEqual(self.user.username, "bob")

    def test_change_username_success(self):
        response = self.client.post(
            reverse("change-username"), {"username": "  robert  "}
        )
        self.assertRedirects(response, reverse("profile"))
        self.user.refresh_from_db()
        self.assertEqual(self.user.username, "robert")

    def test_change_username_rejects_taken_case_insensitive(self):
        User.objects.create_user("Alice", password="xypass12345")
        response = self.client.post(reverse("change-username"), {"username": "alice"})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "already taken")
        self.user.refresh_from_db()
        self.assertEqual(self.user.username, "bob")

    def test_change_username_rejects_invalid_characters(self):
        response = self.client.post(reverse("change-username"), {"username": "not ok!"})
        self.assertEqual(response.status_code, 200)
        self.user.refresh_from_db()
        self.assertEqual(self.user.username, "bob")
        self.assertTrue(self.client.session.get("_auth_user_id"))

    def test_change_password_requires_current_password(self):
        response = self.client.post(
            reverse("change-password"),
            {
                "old_password": "wrongpass",
                "new_password1": "brandnew98765",
                "new_password2": "brandnew98765",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'data-default-panel="security"')
        self.assertNotContains(response, "Password changed.")
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password("oldpass12345"))
        self.assertTrue(self.client.session.get("_auth_user_id"))

    def test_change_password_success_and_login_with_new(self):
        response = self.client.post(
            reverse("change-password"),
            {
                "old_password": "oldpass12345",
                "new_password1": "brandnew98765",
                "new_password2": "brandnew98765",
            },
        )
        self.assertRedirects(response, reverse("profile"))
        self.user.refresh_from_db()
        self.assertFalse(self.user.check_password("oldpass12345"))
        self.assertTrue(self.user.check_password("brandnew98765"))
        self.assertTrue(self.client.session.get("_auth_user_id"))

        logout_client = type(self.client)()
        self.assertTrue(
            logout_client.login(username="bob", password="brandnew98765")
        )

    def test_change_password_rejects_weak_and_mismatched(self):
        response = self.client.post(
            reverse("change-password"),
            {
                "old_password": "oldpass12345",
                "new_password1": "12345678",
                "new_password2": "99999999",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password("oldpass12345"))

    def test_change_password_get_redirects_to_profile(self):
        response = self.client.get(reverse("change-password"))
        self.assertRedirects(response, reverse("profile"))


class NavbarUiTests(TestCase):
    """Flash messages, navbar avatar and theme switch layout regressions."""

    def setUp(self):
        self.user = User.objects.create_user("navuser", password="test12345")
        self.client.force_login(self.user)

    def _css(self):
        from django.contrib.staticfiles import finders

        with open(finders.find("css/ui-refresh.css"), encoding="utf-8") as handle:
            return handle.read()

    def test_flash_message_is_compact_dismissible_markup(self):
        # A real success flash (username change -> redirect -> profile).
        response = self.client.post(
            reverse("change-username"), {"username": "navuser2"}, follow=True
        )
        self.assertContains(response, "alert alert-success flash-message")
        self.assertContains(response, "flash-message-text")
        self.assertContains(response, "flash-close")
        self.assertContains(response, "Username changed")

    def test_viewer_flash_messages_are_fixed_toast_not_flex_item(self):
        # On viewer pages the container is display:flex, so an in-flow
        # alert stretched to full page height. The toast must be fixed.
        css = self._css()
        self.assertIn("body.viewer-page .flash-messages", css)
        segment = css.split("body.viewer-page .flash-messages", 1)[1].split("}", 1)[0]
        self.assertIn("position: fixed", segment)
        self.assertIn("width: min(420px", segment)

    def test_nav_avatar_photo_fills_the_circle(self):
        css = self._css()
        segment = css.split(".nav-avatar {", 1)[1].split("}", 1)[0]
        self.assertIn("padding: 0", segment)
        self.assertNotIn("padding: 2px", segment)
        img_segment = css.split(".nav-avatar img", 1)[1].split("}", 1)[0]
        self.assertIn("object-fit: cover", img_segment)
        self.assertIn("width: 100%", img_segment)
        self.assertIn("height: 100%", img_segment)

    def test_search_palette_is_wide_and_scrolls_internally(self):
        from django.conf import settings as dj_settings
        from django.contrib.staticfiles import finders

        css = (dj_settings.BASE_DIR / "static" / "css" / "style.css").read_text(encoding="utf-8")
        cmdk = css.split(".cmdk {", 1)[1].split("}", 1)[0]
        self.assertIn("min(1080px, 94vw)", cmdk)
        self.assertIn("80dvh", cmdk)
        results = css.split(".cmdk-results {", 1)[1].split("}", 1)[0]
        self.assertIn("min-height: 0", results)
        self.assertIn(".cmdk-results.is-loading", css)
        with open(finders.find("js/command_palette.js"), encoding="utf-8") as handle:
            js = handle.read()
        self.assertIn("is-loading", js)
        self.assertIn("input.select()", js)

    def test_theme_switch_buttons_are_pill_shaped(self):
        css = self._css()
        segment = css.split(".theme-opt {", 1)[1].split("}", 1)[0]
        self.assertIn("border-radius: 999px", segment)
        self.assertNotIn("border-radius: 6px", segment)

    def test_dark_theme_uses_balanced_charcoal_palette(self):
        css = self._css()
        root = css.split(":root {", 1)[1].split("}", 1)[0]
        # Not pitch black, not washed-out gray: a deep charcoal base with
        # distinct raised surfaces for cards, inputs and popovers.
        self.assertIn("--ui-bg: #17191d;", root)
        self.assertIn("--ui-surface: #1e2025;", root)
        self.assertIn("--ui-surface-2: #25282e;", root)
        self.assertIn("--ui-text: #f4f3ef;", root)
        self.assertIn("--ui-muted: #a6aab3;", root)

        response = self.client.get(reverse("dashboard"))
        self.assertContains(response, '<meta name="theme-color" content="#17191D"')

    def test_auth_card_links_do_not_recolor_button_links(self):
        from django.conf import settings as dj_settings

        refresh_css = self._css()
        style_css = (dj_settings.BASE_DIR / "static" / "css" / "style.css").read_text(
            encoding="utf-8"
        )
        # Google sign-up/sign-in are <a class="btn btn-primary"> elements inside
        # .auth-card. A bare ".auth-card a" rule has higher specificity than
        # ".btn-primary" and turns their label near-white on the lime button.
        self.assertIn(".auth-card a:not(.btn)", refresh_css)
        self.assertIn(".auth-card a:not(.btn)", style_css)
        self.assertNotIn(".auth-card a {", refresh_css)
        self.assertNotIn(".auth-card a {", style_css)

    def test_docx_viewer_loading_text_is_readable_on_pale_page(self):
        css = self._css()
        segment = css.split(".docx-viewer .muted {", 1)[1].split("}", 1)[0]
        self.assertIn("#5e626b", segment)

    def test_feature_hover_icon_keeps_contrast(self):
        css = self._css()
        hover_icon = css.split(".features .feature-card:hover .feature-icon {", 1)[1].split("}", 1)[0]
        # The tile must stay lime; a near-white tile with lime glyph vanished.
        self.assertIn("background: var(--ui-accent);", hover_icon)
        self.assertNotIn("background: var(--ui-text);", hover_icon)
        hover_svg = css.split(
            ".features .feature-card:hover .feature-icon svg {", 1
        )[1].split("}", 1)[0]
        self.assertIn("color: var(--ui-accent-ink);", hover_svg)
        self.assertNotIn("color: var(--ui-accent);", hover_svg)

    def test_subject_settings_menu_item_uses_refresh_palette(self):
        css = self._css()
        from django.conf import settings as dj_settings

        style_css = (dj_settings.BASE_DIR / "static" / "css" / "style.css").read_text(
            encoding="utf-8"
        )
        menu = css.split(".subject-settings-menu {", 1)[1].split("}", 1)[0]
        self.assertIn("background: var(--ui-surface);", menu)
        self.assertIn("border: 1px solid var(--ui-line);", menu)
        item = css.split(".subject-settings-menu .settings-menu-item {", 1)[1].split("}", 1)[0]
        self.assertIn("background: transparent;", item)
        self.assertIn("color: var(--ui-text);", item)
        hover = css.split(
            ".subject-settings-menu .settings-menu-item:hover,", 1
        )[1].split("}", 1)[0]
        self.assertIn("background: var(--ui-surface-2);", hover)
        self.assertIn("color: var(--ui-accent);", hover)
        # Legacy rule must no longer render a near-white block via --acev.
        legacy = style_css.split(".settings-menu-item {", 1)[1].split("}", 1)[0]
        self.assertNotIn("var(--acev)", legacy)
        self.assertIn("color: var(--text);", legacy)

    def test_empty_subject_selection_can_be_deleted_and_cleared(self):
        from django.conf import settings as dj_settings

        js = (dj_settings.BASE_DIR / "static" / "js" / "dashboard.js").read_text(
            encoding="utf-8"
        )
        self.assertIn("subjects: (saved.subjects || []).map(Number)", js)
        self.assertIn("data-empty=", js)
        self.assertIn("subjects: [...selection.subjects, s.id]", js)
        # Empty selections show the bar's Delete/Clear actions but not Share or
        # Open Combined Viewer; deleting removes the selected subject itself.
        self.assertIn("countEl.textContent = String(count)", js)
        self.assertIn("if (deleteBtn) deleteBtn.classList.toggle(\"hidden\", !hasSelection);", js)
        self.assertIn("if (shareBtn) shareBtn.classList.toggle(\"hidden\", !hasDocs);", js)
        self.assertIn("api(`${API}/subjects/${id}/`, { method: \"DELETE\" })", js)
        # Clearing must reset subjects too, not keep them selected.
        self.assertIn("setBubbleSelection({topics: [], materials: [], subjects: []});", js)
        response = self.client.get(reverse("dashboard"))
        self.assertContains(response, "dashboard.js?v=46")

    def test_dashboard_drag_drop_supports_moving_docs_and_reordering_subjects(self):
        from django.conf import settings as dj_settings

        js = (dj_settings.BASE_DIR / "static" / "js" / "dashboard.js").read_text(
            encoding="utf-8"
        )
        css = self._css()
        for snippet in [
            "setupTopicDropZone",
            "moveMaterialToTopic",
            "setupSubjectGridDragAndDrop",
            "persistSubjectOrder",
            "/subjects/reorder/",
            "material-drop-target",
            "subject-drop-before",
            "draggable = true",
        ]:
            self.assertIn(snippet, js)
        for snippet in [".material-drag-handle", ".topic-card.material-drop-target", ".subject-card.subject-drop-before"]:
            self.assertIn(snippet, css)
        # Subject reordering must work in both directions (the old
        # pointer-midpoint check made bottom-to-up / right-to-left drops
        # reinsert the card into its old slot).
        self.assertIn("targetIndex < draggedIndex", js)
        self.assertIn("grid.insertBefore(draggedCard, target)", js)
        self.assertNotIn("event.clientY > rect.top + rect.height / 2", js)
        # Dropping in the grid gap resolves to the nearest card instead of
        # appending, and a row moved once without reloading reads its current
        # topic so it can be dragged again.
        self.assertIn("event.clientY > lowest", js)
        self.assertIn("sourceTopicId: Number(li.dataset.topicId)", js)
        # Touch devices have no HTML5 drag events, so a pointer-event layer
        # long-presses items and reuses the same drop helpers.
        for snippet in [
            "setupTouchDrag",
            "beginTouchDrag",
            "TOUCH_LONG_PRESS_MS",
            "touchmove",
            "elementFromPoint",
        ]:
            self.assertIn(snippet, js)
        # Auto-scroll keeps off-screen drop targets reachable during a drag,
        # and cross-topic moves are guarded against racing a concurrent
        # reorder. Indicator cleanup is tracked per drag instead of sweeping
        # the whole document on every dragover.
        for snippet in [
            "startDragAutoScroll",
            "stopDragAutoScroll",
            "noteDragPointerPosition",
            "materialMoveSaving",
            'document.body.classList.add("drag-active")',
            "trackSubjectIndicator",
            "trackMaterialIndicator",
        ]:
            self.assertIn(snippet, js)
        for snippet in [
            ".touch-drag-ghost",
            "body.drag-active",
            ".drop-landing",
            "@media (hover: none)",
            "@media (prefers-reduced-motion: reduce)",
        ]:
            self.assertIn(snippet, css)
        response = self.client.get(reverse("dashboard"))
        self.assertContains(response, "dashboard.js?v=46")
        self.assertContains(response, "ui-refresh.css?v=22")

    def test_dashboard_drag_drop_reorders_documents_within_a_topic(self):
        from django.conf import settings as dj_settings

        js = (dj_settings.BASE_DIR / "static" / "js" / "dashboard.js").read_text(
            encoding="utf-8"
        )
        css = self._css()
        for snippet in [
            "planMaterialReorder",
            "reorderMaterialInTopic",
            "persistMaterialOrder",
            "/materials/reorder/",
            "material-drop-before",
            "material-drop-after",
            "targetRow.nextElementSibling",
            "materialRowsIn(topicCard)",
            "showTopicDropState",
            "touchTopicFromCard",
            "pulseDropLanding",
        ]:
            self.assertIn(snippet, js)
        for snippet in [
            ".material-list li.material-row.material-drop-before",
            ".material-list li.material-row.material-drop-after",
            ".material-list li.material-row.drop-landing",
        ]:
            self.assertIn(snippet, css)

    def test_subject_page_topic_controls_are_collapsible_and_editable(self):
        from django.conf import settings as dj_settings

        response = self.client.get(reverse("dashboard"))
        # Add Topic composer is collapsed behind its own toggle.
        self.assertContains(response, 'id="topic-composer"')
        self.assertContains(response, 'class="card topic-composer"')
        self.assertContains(response, 'id="topic-form-toggle"')
        self.assertContains(response, 'aria-controls="topic-form"')
        self.assertContains(response, 'id="topic-form" class="form-row hidden" hidden')
        self.assertContains(response, "Add Topic")
        # Add material panel starts compact and opens from its toggle.
        self.assertContains(response, 'class="topic-add-toggle"')
        self.assertContains(response, 'class="topic-add-body hidden" hidden')
        self.assertContains(response, 'class="upload-form form-row"')
        self.assertContains(response, 'class="url-upload-form form-row"')
        # Topic viewer button is replaced by inline title editing.
        self.assertNotContains(response, "Open topic viewer")
        self.assertNotContains(response, 'class="topic-viewer')
        self.assertContains(response, 'class="topic-edit btn btn-ghost btn-sm"')
        self.assertContains(response, 'class="topic-rename-form hidden" hidden')
        self.assertContains(response, 'class="topic-rename-input"')
        self.assertContains(response, "dashboard.js?v=46")
        self.assertContains(response, "ui-refresh.css?v=22")
        self.assertContains(response, "polish.css?v=3")
        self.assertContains(response, "responsive.css?v=5")

        js = (dj_settings.BASE_DIR / "static" / "js" / "dashboard.js").read_text(
            encoding="utf-8"
        )
        for snippet in [
            "topic-form-toggle",
            "topic-add-toggle",
            "topic-add-body-",
            "topic-edit",
            "topic-rename-form",
            "topic-rename-input",
            "Could not rename topic",
            "api(`${API}/topics/${topic.id}/`",
        ]:
            self.assertIn(snippet, js)
        polish_css = (
            dj_settings.BASE_DIR / "static" / "css" / "polish.css"
        ).read_text(encoding="utf-8")
        for snippet in [
            ".topic-composer-toggle",
            ".topic-add-toggle",
            ".topic-add-body[hidden]",
            ".topic-rename-form",
            ".topic-card.is-editing",
        ]:
            self.assertIn(snippet, polish_css)

    def test_profile_settings_sidebar_is_collapsible_and_switches_panels(self):
        from django.conf import settings as dj_settings

        js = (dj_settings.BASE_DIR / "static" / "js" / "profile.js").read_text(
            encoding="utf-8"
        )
        css = self._css()
        for snippet in [
            "profile-sidebar-toggle",
            "is-sidebar-collapsed",
            "studyhub:profile-sidebar-collapsed",
            "data-profile-panel",
            "activatePanel",
            'setAttribute("aria-expanded"',
            "hashchange",
        ]:
            self.assertIn(snippet, js)
        for snippet in [
            ".profile-settings-shell",
            ".profile-settings.is-sidebar-collapsed .profile-settings-shell",
            ".profile-sidebar-nav",
            ".profile-panel[hidden]",
            ".profile-settings.is-enhanced .profile-panel.is-active",
            ".profile-field-grid",
        ]:
            self.assertIn(snippet, css)
        response = self.client.get(reverse("profile"))
        self.assertContains(response, "js/profile.js?v=4")
