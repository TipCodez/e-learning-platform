import csv
import re
from io import StringIO

from django.core import mail
from django.test import TestCase, override_settings
from django.urls import reverse

from accounts.models import CustomUser
from organizations.models import OrganizationLearner, OrganizationReport


@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class BulkLearnerPasswordSetupTests(TestCase):
    def setUp(self):
        self.organization = CustomUser.objects.create_user(
            email="org@example.com",
            password="Password12345",
            role=CustomUser.Role.ORGANIZATION,
        )

    def test_bulk_created_learner_gets_password_setup_email(self):
        self.client.force_login(self.organization)
        response = self.client.post(
            reverse("organizations:bulk_learners"),
            {"emails": "new.learner@example.com", "department": "Engineering", "active": "on"},
        )
        self.assertEqual(response.status_code, 200)
        learner = CustomUser.objects.get(email="new.learner@example.com")
        self.assertFalse(learner.has_usable_password())
        self.assertTrue(OrganizationLearner.objects.filter(organization=self.organization, learner=learner).exists())
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("Set up your Acadeval learner account", mail.outbox[0].subject)
        self.assertIn("/accounts/reset/", mail.outbox[0].body)

    def test_bulk_password_setup_link_allows_learner_to_set_password(self):
        self.client.force_login(self.organization)
        self.client.post(reverse("organizations:bulk_learners"), {"emails": "setup.learner@example.com", "active": "on"})
        learner = CustomUser.objects.get(email="setup.learner@example.com")
        setup_url = re.search(r"http://testserver(?P<path>/accounts/reset/[^\s]+)", mail.outbox[0].body).group("path")

        self.client.logout()
        get_response = self.client.get(setup_url, follow=True)
        self.assertEqual(get_response.status_code, 200)
        post_url = get_response.redirect_chain[-1][0] if get_response.redirect_chain else setup_url
        response = self.client.post(
            post_url,
            {"new_password1": "LearnerStrongPass123", "new_password2": "LearnerStrongPass123"},
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        learner.refresh_from_db()
        self.assertTrue(learner.has_usable_password())
        self.assertTrue(self.client.login(username="setup.learner@example.com", password="LearnerStrongPass123"))

    def test_existing_bulk_learner_is_attached_without_password_email(self):
        learner = CustomUser.objects.create_user(email="existing.learner@example.com", password="Password12345")
        self.client.force_login(self.organization)
        response = self.client.post(reverse("organizations:bulk_learners"), {"emails": learner.email, "active": "on"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(mail.outbox), 0)
        self.assertTrue(OrganizationLearner.objects.filter(organization=self.organization, learner=learner).exists())

from assessments.models import Assignment, AssignmentSubmission, Quiz, QuizAttempt
from courses.models import Course, Lesson, Module
from enrollments.models import CourseProgress, Enrollment, LessonProgress


class OrganizationPerformanceReportTests(TestCase):
    def setUp(self):
        self.organization = CustomUser.objects.create_user(
            email="reports.org@example.com",
            password="Password12345",
            role=CustomUser.Role.ORGANIZATION,
        )
        self.other_organization = CustomUser.objects.create_user(
            email="other.org@example.com",
            password="Password12345",
            role=CustomUser.Role.ORGANIZATION,
        )
        self.instructor = CustomUser.objects.create_user(
            email="reports.teacher@example.com",
            password="Password12345",
            role=CustomUser.Role.INSTRUCTOR,
        )
        self.learner = CustomUser.objects.create_user(email="reports.learner@example.com", password="Password12345")
        self.other_learner = CustomUser.objects.create_user(email="other.learner@example.com", password="Password12345")
        OrganizationLearner.objects.create(organization=self.organization, learner=self.learner, department="Security")
        OrganizationLearner.objects.create(organization=self.other_organization, learner=self.other_learner)
        self.course = Course.objects.create(
            instructor=self.instructor,
            title="Canvas Style Reporting",
            description="Reporting course",
            status=Course.Status.PUBLISHED,
        )
        module = Module.objects.create(course=self.course, title="Module 1", order=1)
        lesson = Lesson.objects.create(module=module, title="Lesson 1", order=1)
        enrollment = Enrollment.objects.create(student=self.learner, course=self.course)
        CourseProgress.objects.create(enrollment=enrollment, percentage=50, completed_lessons=1, total_lessons=2)
        LessonProgress.objects.create(enrollment=enrollment, lesson=lesson, completed=True)
        quiz = Quiz.objects.create(course=self.course, title="Checkpoint")
        QuizAttempt.objects.create(quiz=quiz, student=self.learner, score=88, passed=True)
        assignment = Assignment.objects.create(course=self.course, title="Lab", instructions="Submit work")
        AssignmentSubmission.objects.create(assignment=assignment, student=self.learner, score=92, feedback="Good work")

    def test_reports_show_learner_progress_scores_and_lessons(self):
        self.client.force_login(self.organization)
        response = self.client.get(reverse("organizations:reports"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "reports.learner@example.com")
        self.assertContains(response, "50.0%")
        self.assertContains(response, "88.0%")
        self.assertContains(response, "92")
        self.assertContains(response, "1 completed")

    def test_learner_performance_detail_is_scoped_to_organization(self):
        self.client.force_login(self.organization)
        response = self.client.get(reverse("organizations:learner_performance", args=[self.learner.id]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Canvas Style Reporting")
        self.assertContains(response, "Checkpoint")
        self.assertContains(response, "Lab")

        blocked = self.client.get(reverse("organizations:learner_performance", args=[self.other_learner.id]))
        self.assertEqual(blocked.status_code, 404)

    def test_export_contains_performance_columns(self):
        self.client.force_login(self.organization)
        response = self.client.get(reverse("organizations:export_report"))
        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        self.assertIn("completed_lessons", content)
        self.assertIn("quiz_average", content)
        self.assertIn("assignment_average", content)
        self.assertIn("reports.learner@example.com", content)

    def test_reports_show_learner_name_and_email(self):
        self.learner.first_name = "Amina"
        self.learner.last_name = "Mensah"
        self.learner.save(update_fields=["first_name", "last_name"])
        self.client.force_login(self.organization)
        response = self.client.get(reverse("organizations:reports"))
        self.assertContains(response, "Amina Mensah")
        self.assertContains(response, "reports.learner@example.com")

    def test_reports_filter_by_name_email_course_and_completion(self):
        self.learner.first_name = "Amina"
        self.learner.last_name = "Mensah"
        self.learner.save(update_fields=["first_name", "last_name"])
        incomplete = CustomUser.objects.create_user(email="incomplete.learner@example.com", password="Password12345")
        OrganizationLearner.objects.create(organization=self.organization, learner=incomplete, department="Security")
        incomplete_enrollment = Enrollment.objects.create(student=incomplete, course=self.course)
        CourseProgress.objects.create(enrollment=incomplete_enrollment, percentage=25, completed_lessons=0, total_lessons=2)
        Enrollment.objects.filter(student=self.learner, course=self.course).update(status=Enrollment.Status.COMPLETED)

        self.client.force_login(self.organization)
        by_name = self.client.get(reverse("organizations:reports"), {"q": "Amina"})
        self.assertContains(by_name, "Amina Mensah")
        self.assertNotContains(by_name, "incomplete.learner@example.com")

        by_email = self.client.get(reverse("organizations:reports"), {"q": "incomplete.learner@example.com"})
        self.assertContains(by_email, "incomplete.learner@example.com")
        self.assertNotContains(by_email, "Amina Mensah")

        by_course = self.client.get(reverse("organizations:reports"), {"q": "Canvas Style"})
        self.assertContains(by_course, "Amina Mensah")
        self.assertContains(by_course, "incomplete.learner@example.com")

        completed = self.client.get(reverse("organizations:reports"), {"status": "completed"})
        self.assertContains(completed, "Amina Mensah")
        self.assertNotContains(completed, "incomplete.learner@example.com")

        not_completed = self.client.get(reverse("organizations:reports"), {"status": "not_completed"})
        self.assertContains(not_completed, "incomplete.learner@example.com")
        self.assertNotContains(not_completed, "Amina Mensah")

    def test_export_respects_filters_and_includes_name_and_email(self):
        self.learner.first_name = "Amina"
        self.learner.last_name = "Mensah"
        self.learner.save(update_fields=["first_name", "last_name"])
        other = CustomUser.objects.create_user(email="csv.other@example.com", password="Password12345")
        OrganizationLearner.objects.create(organization=self.organization, learner=other)
        self.client.force_login(self.organization)
        response = self.client.get(reverse("organizations:export_report"), {"q": "Amina"})
        content = response.content.decode()
        self.assertIn("name,email", content)
        self.assertIn("Amina Mensah", content)
        self.assertIn("reports.learner@example.com", content)
        self.assertNotIn("csv.other@example.com", content)

    def test_course_and_completion_filters_scope_reports_export_and_snapshot(self):
        Enrollment.objects.filter(student=self.learner, course=self.course).update(status=Enrollment.Status.COMPLETED)
        second_course = Course.objects.create(instructor=self.instructor, title="Second course")
        second_enrollment = Enrollment.objects.create(student=self.learner, course=second_course)
        CourseProgress.objects.create(enrollment=second_enrollment, percentage=20)
        module = Module.objects.create(course=second_course, title="Second module")
        lesson = Lesson.objects.create(module=module, title="Second lesson")
        LessonProgress.objects.create(enrollment=second_enrollment, lesson=lesson, completed=True)
        quiz = Quiz.objects.create(course=second_course, title="Second quiz")
        QuizAttempt.objects.create(quiz=quiz, student=self.learner, score=20)
        assignment = Assignment.objects.create(course=second_course, title="Second assignment")
        AssignmentSubmission.objects.create(assignment=assignment, student=self.learner, score=25)
        Enrollment.objects.create(student=self.other_learner, course=self.course)
        first_quiz = Quiz.objects.get(course=self.course)
        QuizAttempt.objects.create(quiz=first_quiz, student=self.other_learner, score=0)
        self.client.force_login(self.organization)
        report_url = reverse("organizations:reports")
        filters = {"course": self.course.slug, "status": "completed"}
        response = self.client.get(report_url, filters)
        summary = response.context["summary"]
        self.assertEqual(summary["learners"], 1)
        self.assertEqual(summary["enrollments"], 1)
        self.assertEqual(summary["completed"], 1)
        self.assertEqual(summary["lessons_completed"], 1)
        self.assertEqual(summary["quiz_average"], 88)
        self.assertEqual(summary["assignment_average"], 92)
        self.assertEqual(
            [row["course_id"] for row in response.context["course_rows"]], [self.course.pk],
        )
        self.assertEqual(response.context["course_rows"][0]["quiz_average"], 88)

        export = self.client.get(reverse("organizations:export_report"), filters)
        rows = list(csv.DictReader(StringIO(export.content.decode())))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["email"], self.learner.email)
        self.assertEqual(rows[0]["average_progress"], "50.0")
        self.assertEqual(rows[0]["completed_lessons"], "1")
        self.assertEqual(rows[0]["quiz_average"], "88.0")
        self.assertEqual(rows[0]["assignment_average"], "92.0")

        snapshot = self.client.post(reverse("organizations:generate_report"), query_params=filters)
        self.assertRedirects(snapshot, response.wsgi_request.get_full_path())
        saved_snapshot = OrganizationReport.objects.get(organization=self.organization)
        self.assertIn(f"Course: {self.course.title}", saved_snapshot.summary)
        self.assertIn("Average quiz score: 88.0", saved_snapshot.summary)

        incomplete = self.client.get(report_url, {**filters, "status": "not_completed"})
        self.assertContains(incomplete, "No learners match these filters.")
        by_course_search = self.client.get(report_url, {"q": self.course.title, "status": "completed"})
        self.assertEqual(by_course_search.context["summary"]["enrollments"], 1)
        detail_url = reverse("organizations:learner_performance", args=[self.learner.pk])
        detail = self.client.get(detail_url, filters)
        self.assertContains(detail, "Checkpoint")
        self.assertNotContains(detail, "Second quiz")

    def test_reports_reject_course_outside_organization_roster(self):
        outside_course = Course.objects.create(instructor=self.instructor, title="Outside course")
        Enrollment.objects.create(student=self.other_learner, course=outside_course)
        self.client.force_login(self.organization)
        response = self.client.get(reverse("organizations:reports"))
        self.assertNotContains(response, outside_course.title)
        for route in ("organizations:reports", "organizations:export_report"):
            with self.subTest(route=route):
                response = self.client.get(reverse(route), {"course": outside_course.slug})
                self.assertEqual(response.status_code, 404)


class OrganizationSnapshotClearTests(TestCase):
    def setUp(self):
        self.organization = CustomUser.objects.create_user(
            email="clear.org@example.com",
            password="Password12345",
            role=CustomUser.Role.ORGANIZATION,
        )
        self.other_organization = CustomUser.objects.create_user(
            email="clear.other@example.com",
            password="Password12345",
            role=CustomUser.Role.ORGANIZATION,
        )

    def test_clear_snapshots_deletes_only_current_organization_reports(self):
        OrganizationReport.objects.create(organization=self.organization, title="Report 1", summary="A")
        OrganizationReport.objects.create(organization=self.organization, title="Report 2", summary="B")
        OrganizationReport.objects.create(organization=self.other_organization, title="Other", summary="C")
        self.client.force_login(self.organization)

        response = self.client.post(reverse("organizations:clear_reports"))
        self.assertRedirects(response, reverse("organizations:reports"))
        self.assertFalse(OrganizationReport.objects.filter(organization=self.organization).exists())
        self.assertEqual(OrganizationReport.objects.filter(organization=self.other_organization).count(), 1)

    def test_reports_page_shows_clear_snapshots_button(self):
        self.client.force_login(self.organization)
        response = self.client.get(reverse("organizations:reports"))
        self.assertContains(response, "Clear Snapshots")
        self.assertContains(response, reverse("organizations:clear_reports"))

