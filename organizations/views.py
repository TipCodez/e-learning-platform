import csv

from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.db import models
from django.db.models import Avg, Count, Exists, Max, OuterRef, Q
from django.db.models.functions import Coalesce, Concat
from django.http import HttpResponse, QueryDict
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.http import content_disposition_header
from django.utils.text import slugify
from django.views.decorators.http import require_POST

from accounts.tokens import send_password_setup_email
from assessments.models import AssignmentSubmission, QuizAttempt
from courses.models import Course
from enrollments.models import CourseProgress, Enrollment, LessonProgress
from organizations.forms import BulkLearnerUploadForm, OrganizationEnrollmentForm, OrganizationLearnerForm
from organizations.models import OrganizationEnrollment, OrganizationLearner, OrganizationReport


User = get_user_model()


def _require_org(user):
    return user.is_organization or user.is_platform_admin


def _unique_username(email):
    base = slugify(email.split("@")[0]) or "learner"
    username = base
    counter = 2
    while User.objects.filter(username=username).exists():
        username = f"{base}{counter}"
        counter += 1
    return username


def _organization_records(user):
    return OrganizationLearner.objects.select_related("learner").filter(organization=user)


def _report_courses(user):
    learner_ids = _organization_records(user).values("learner_id")
    enrollments = Enrollment.objects.filter(student_id__in=learner_ids, course_id=OuterRef("pk"))
    return Course.objects.filter(Exists(enrollments)).order_by("title", "pk")


def _report_filters(request, courses):
    filters = QueryDict(mutable=True)
    for name in ("q", "course", "status"):
        value = request.GET.get(name, "").strip()
        if value:
            filters[name] = value
    course = get_object_or_404(courses, slug=filters["course"]) if "course" in filters else None
    if filters.get("status") not in ("completed", "not_completed"):
        filters.pop("status", None)
    return filters, course


def _report_scope(records, filters, course):
    enrollments = Enrollment.objects.filter(student_id__in=records.values("learner_id"))
    if course:
        enrollments = enrollments.filter(course=course)

    query = filters.get("q")
    if query:
        named_records = records.alias(
            full_name=Concat("learner__first_name", models.Value(" "), "learner__last_name"),
        ).filter(
            Q(full_name__icontains=" ".join(query.split()))
            | Q(learner__email__icontains=query)
        )
        enrollments = enrollments.filter(
            Q(student_id__in=named_records.values("learner_id")) | Q(course__title__icontains=query)
        )

    matching_enrollments = enrollments.filter(student_id=OuterRef("learner_id"))
    has_enrollment = Exists(matching_enrollments)
    has_incomplete = Exists(matching_enrollments.exclude(status=Enrollment.Status.COMPLETED))
    if course:
        records = records.filter(has_enrollment)
    elif query:
        records = records.filter(Q(pk__in=named_records.values("pk")) | has_enrollment)

    # Across all courses, a learner is complete only when every matching enrollment is complete.
    if filters.get("status") == "completed":
        records = records.filter(has_enrollment, ~has_incomplete)
    elif filters.get("status") == "not_completed":
        records = records.filter(~has_enrollment | has_incomplete)
    return records, enrollments.filter(student_id__in=records.values("learner_id"))


def _report_activity(enrollments):
    student_enrollments = enrollments.filter(student_id=OuterRef("student_id"))
    return (
        LessonProgress.objects.filter(enrollment__in=enrollments, completed=True),
        QuizAttempt.objects.filter(Exists(student_enrollments.filter(course_id=OuterRef("quiz__course_id")))),
        AssignmentSubmission.objects.filter(Exists(student_enrollments.filter(course_id=OuterRef("assignment__course_id")))),
    )


def _learner_performance_rows(records, enrollments, activity):
    lessons, quizzes, assignments = activity
    progress_by_student = {}
    for enrollment in enrollments.select_related("progress"):
        progress = getattr(enrollment, "progress", None)
        item = progress_by_student.setdefault(
            enrollment.student_id,
            {"enrollments": 0, "completed_courses": 0, "progress_total": 0, "last_accessed_at": None},
        )
        item["enrollments"] += 1
        if enrollment.status == Enrollment.Status.COMPLETED:
            item["completed_courses"] += 1
        item["progress_total"] += progress.percentage if progress else 0
        if enrollment.last_accessed_at and (not item["last_accessed_at"] or enrollment.last_accessed_at > item["last_accessed_at"]):
            item["last_accessed_at"] = enrollment.last_accessed_at

    completed_lessons = dict(
        lessons.values("enrollment__student_id")
        .annotate(total=Count("id"))
        .values_list("enrollment__student_id", "total")
    )
    quiz_stats = {
        row["student_id"]: row
        for row in quizzes.values("student_id").annotate(
            attempts=Count("id"), average_score=Avg("score"), passed=Count("id", filter=Q(passed=True)),
        )
    }
    assignment_stats = {
        row["student_id"]: row
        for row in assignments.values("student_id").annotate(
            submissions=Count("id"), graded=Count("id", filter=Q(score__isnull=False)),
            average_score=Avg("score"), last_submitted=Max("submitted_at"),
        )
    }

    rows = []
    for record in records:
        progress = progress_by_student.get(record.learner_id, {"enrollments": 0, "completed_courses": 0, "progress_total": 0, "last_accessed_at": None})
        quiz = quiz_stats.get(record.learner_id, {})
        assignment = assignment_stats.get(record.learner_id, {})
        enrollments_count = progress["enrollments"]
        average_progress = round(progress["progress_total"] / enrollments_count, 1) if enrollments_count else 0
        quiz_attempts = quiz.get("attempts", 0) or 0
        quiz_passed = quiz.get("passed", 0) or 0
        learner_name = record.learner.get_full_name() or record.learner.email
        rows.append(
            {
                "record": record,
                "learner_name": learner_name,
                "learner": record.learner,
                "enrollments": enrollments_count,
                "completed_courses": progress["completed_courses"],
                "average_progress": average_progress,
                "completed_lessons": completed_lessons.get(record.learner_id, 0),
                "quiz_attempts": quiz_attempts,
                "quiz_average": round(quiz.get("average_score") or 0, 1),
                "quiz_pass_rate": round((quiz_passed / quiz_attempts) * 100, 1) if quiz_attempts else 0,
                "assignment_submissions": assignment.get("submissions", 0) or 0,
                "graded_assignments": assignment.get("graded", 0) or 0,
                "assignment_average": round(assignment.get("average_score") or 0, 1),
                "last_activity": max(
                    (date for date in (assignment.get("last_submitted"), progress["last_accessed_at"]) if date),
                    default=None,
                ),
            }
        )
    return rows


def _course_performance_rows(enrollments, activity):
    lessons, quizzes, assignments = activity
    completion = Q(status=Enrollment.Status.COMPLETED)
    rows = list(enrollments.values("course_id", "course__title").annotate(
        learners=Count("pk"),
        completed=Count("pk", filter=completion),
        average_progress=Avg(Coalesce("progress__percentage", 0)),
    ).order_by("course__title", "course_id"))
    lesson_counts = dict(
        lessons.values("enrollment__course_id").annotate(total=Count("pk")).values_list("enrollment__course_id", "total")
    )
    quiz_stats = {
        row["quiz__course_id"]: row
        for row in quizzes.values("quiz__course_id").annotate(
            attempts=Count("pk"), average=Avg("score"), passed=Count("pk", filter=Q(passed=True)),
        )
    }
    assignment_stats = {
        row["assignment__course_id"]: row
        for row in assignments.values("assignment__course_id").annotate(
            submissions=Count("pk"), graded=Count("pk", filter=Q(score__isnull=False)), average=Avg("score"),
        )
    }
    for row in rows:
        course_id = row["course_id"]
        quiz = quiz_stats.get(course_id, {})
        assignment = assignment_stats.get(course_id, {})
        attempts = quiz.get("attempts", 0)
        row.update(
            course_title=row["course__title"],
            average_progress=round(row["average_progress"], 1),
            lessons_completed=lesson_counts.get(course_id, 0),
            quiz_attempts=attempts,
            quiz_average=round(quiz.get("average") or 0, 1),
            quiz_pass_rate=round(100 * quiz["passed"] / attempts, 1) if attempts else 0,
            assignment_submissions=assignment.get("submissions", 0),
            graded_assignments=assignment.get("graded", 0),
            assignment_average=round(assignment.get("average") or 0, 1),
        )
    return rows


def _report_summary(learner_count, enrollments, activity):
    lessons, quizzes, assignments = activity
    totals = enrollments.aggregate(
        enrollments=Count("pk"),
        completed=Count("pk", filter=Q(status=Enrollment.Status.COMPLETED)),
        average_progress=Avg(Coalesce("progress__percentage", 0)),
        courses=Count("course_id", distinct=True),
    )
    quiz_totals = quizzes.aggregate(average=Avg("score"), attempts=Count("pk"))
    return {
        **totals,
        "learners": learner_count,
        "average_progress": round(totals["average_progress"] or 0, 1),
        "lessons_completed": lessons.count(),
        "quiz_average": round(quiz_totals["average"] or 0, 1),
        "quiz_attempts": quiz_totals["attempts"],
        "assignment_average": round(assignments.aggregate(average=Avg("score"))["average"] or 0, 1),
    }


def _learner_detail_context(membership, course=None):
    learner = membership.learner
    enrollments = Enrollment.objects.select_related("course", "progress").filter(student=learner).order_by("course__title")
    if course:
        enrollments = enrollments.filter(course=course)
    course_rows = []
    for enrollment in enrollments:
        course = enrollment.course
        lessons_completed = LessonProgress.objects.filter(enrollment=enrollment, completed=True).count()
        quiz_attempts = QuizAttempt.objects.select_related("quiz").filter(student=learner, quiz__course=course).order_by("-started_at")
        assignment_submissions = AssignmentSubmission.objects.select_related("assignment").filter(student=learner, assignment__course=course).order_by("-submitted_at")
        course_rows.append(
            {
                "enrollment": enrollment,
                "course": course,
                "progress": getattr(enrollment, "progress", None),
                "lessons_completed": lessons_completed,
                "quiz_attempts": quiz_attempts,
                "quiz_average": round(quiz_attempts.aggregate(avg=Avg("score"))["avg"] or 0, 1),
                "assignment_submissions": assignment_submissions,
                "assignment_average": round(assignment_submissions.aggregate(avg=Avg("score"))["avg"] or 0, 1),
            }
        )
    return {"membership": membership, "learner": learner, "course_rows": course_rows}


@login_required
def learners(request):
    if not _require_org(request.user):
        messages.error(request, "Organization access required.")
        return redirect("dashboards:home")
    form = OrganizationLearnerForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        learner = User.objects.filter(email__iexact=form.cleaned_data["learner_email"]).first()
        if not learner:
            messages.error(request, "No user exists with that email.")
        else:
            OrganizationLearner.objects.update_or_create(
                organization=request.user,
                learner=learner,
                defaults={"department": form.cleaned_data["department"], "active": form.cleaned_data["active"]},
            )
            messages.success(request, "Learner added.")
            return redirect("organizations:learners")
    records = _organization_records(request.user)
    return render(request, "organizations/learners.html", {"form": form, "records": records})


@login_required
def learner_performance(request, learner_id):
    if not _require_org(request.user):
        messages.error(request, "Organization access required.")
        return redirect("dashboards:home")
    membership = get_object_or_404(_organization_records(request.user), learner_id=learner_id)
    filters, course = _report_filters(request, _report_courses(request.user))
    context = _learner_detail_context(membership, course)
    context["filter_query"] = filters.urlencode()
    return render(request, "organizations/learner_performance.html", context)


@login_required
def bulk_learners(request):
    if not _require_org(request.user):
        messages.error(request, "Organization access required.")
        return redirect("dashboards:home")
    form = BulkLearnerUploadForm(request.POST or None, request.FILES or None)
    result = None
    if request.method == "POST" and form.is_valid():
        created_users = 0
        attached = 0
        setup_emails_sent = 0
        for email in form.cleaned_data["emails"]:
            learner = User.objects.filter(email__iexact=email).first()
            if not learner:
                learner = User.objects.create(username=_unique_username(email), email=email, role=User.Role.STUDENT)
                learner.set_unusable_password()
                learner.save(update_fields=["password"])
                created_users += 1
                setup_emails_sent += send_password_setup_email(request, learner, organization=request.user)
            OrganizationLearner.objects.update_or_create(
                organization=request.user,
                learner=learner,
                defaults={"department": form.cleaned_data["department"], "active": form.cleaned_data["active"]},
            )
            attached += 1
        result = {"attached": attached, "created_users": created_users, "setup_emails_sent": setup_emails_sent}
        messages.success(request, f"Processed {attached} learners.")
    return render(request, "organizations/bulk_learners.html", {"form": form, "result": result})


@login_required
def bulk_enroll(request):
    if not _require_org(request.user):
        messages.error(request, "Organization access required.")
        return redirect("dashboards:home")
    form = OrganizationEnrollmentForm(request.POST or None, organization=request.user)
    if request.method == "POST" and form.is_valid():
        course = form.cleaned_data["course"]
        learner_ids = [int(value) for value in form.cleaned_data["learners"]]
        org_enrollment = OrganizationEnrollment.objects.create(organization=request.user, course=course)
        enrolled = 0
        for learner in User.objects.filter(id__in=learner_ids):
            org_enrollment.learners.add(learner)
            enrollment, created = Enrollment.objects.get_or_create(student=learner, course=course)
            CourseProgress.objects.get_or_create(enrollment=enrollment)
            enrolled += 1 if created else 0
        messages.success(request, f"Bulk enrollment complete. {enrolled} new learners enrolled.")
        return redirect("organizations:reports")
    return render(request, "organizations/bulk_enroll.html", {"form": form})


@login_required
def reports(request):
    if not _require_org(request.user):
        messages.error(request, "Organization access required.")
        return redirect("dashboards:home")
    courses = _report_courses(request.user)
    filters, selected_course = _report_filters(request, courses)
    records, enrollments = _report_scope(_organization_records(request.user), filters, selected_course)
    activity = _report_activity(enrollments)
    learner_rows = _learner_performance_rows(records, enrollments, activity)
    reports_qs = OrganizationReport.objects.filter(organization=request.user).order_by("-generated_at")
    return render(
        request,
        "organizations/reports.html",
        {
            "summary": _report_summary(len(learner_rows), enrollments, activity),
            "reports": reports_qs,
            "courses": courses,
            "selected_course": selected_course,
            "course_rows": _course_performance_rows(enrollments, activity),
            "learner_rows": learner_rows,
            "filters": filters,
            "filter_query": filters.urlencode(),
        },
    )


@login_required
@require_POST
def generate_report(request):
    if not _require_org(request.user):
        messages.error(request, "Organization access required.")
        return redirect("dashboards:home")
    filters, course = _report_filters(request, _report_courses(request.user))
    records, enrollments = _report_scope(_organization_records(request.user), filters, course)
    summary = _report_summary(records.count(), enrollments, _report_activity(enrollments))
    lines = [f"Course: {course.title}" if course else "Course: All courses"]
    if filters.get("q"):
        lines.append(f"Search: {filters['q']}")
    if filters.get("status"):
        lines.append(f"Completion: {filters['status'].replace('_', ' ').capitalize()}")
    lines.extend([
        f"Learners: {summary['learners']}",
        f"Enrollments: {summary['enrollments']}",
        f"Completed enrollments: {summary['completed']}",
        f"Lessons completed: {summary['lessons_completed']}",
        f"Average quiz score: {summary['quiz_average']}",
        f"Average assignment score: {summary['assignment_average']}",
        f"Courses represented: {summary['courses']}",
    ])
    OrganizationReport.objects.create(
        organization=request.user, title="Organization training report", summary="\n".join(lines),
    )
    messages.success(request, "Organization report generated.")
    report_url = reverse("organizations:reports")
    return redirect(f"{report_url}?{filters.urlencode()}" if filters else report_url)


@login_required
@require_POST
def clear_reports(request):
    if not _require_org(request.user):
        messages.error(request, "Organization access required.")
        return redirect("dashboards:home")
    deleted, _ = OrganizationReport.objects.filter(organization=request.user).delete()
    label = "snapshot" if deleted == 1 else "snapshots"
    messages.success(request, f"Cleared {deleted} generated {label}.")
    return redirect("organizations:reports")
@login_required
def export_report(request):
    if not _require_org(request.user):
        messages.error(request, "Organization access required.")
        return redirect("dashboards:home")
    filters, course = _report_filters(request, _report_courses(request.user))
    records, enrollments = _report_scope(_organization_records(request.user), filters, course)
    response = HttpResponse(content_type="text/csv")
    filename = f"organization-learner-performance-{course.slug}" if course else "organization-learner-performance"
    response["Content-Disposition"] = content_disposition_header(True, f"{filename}.csv")
    writer = csv.writer(response)
    writer.writerow([
        "name",
        "email",
        "department",
        "active",
        "enrollments",
        "completed_courses",
        "average_progress",
        "completed_lessons",
        "quiz_attempts",
        "quiz_average",
        "quiz_pass_rate",
        "assignment_submissions",
        "graded_assignments",
        "assignment_average",
        "last_activity",
    ])
    for row in _learner_performance_rows(records, enrollments, _report_activity(enrollments)):
        writer.writerow([
            row["learner_name"],
            row["learner"].email,
            row["record"].department,
            row["record"].active,
            row["enrollments"],
            row["completed_courses"],
            row["average_progress"],
            row["completed_lessons"],
            row["quiz_attempts"],
            row["quiz_average"],
            row["quiz_pass_rate"],
            row["assignment_submissions"],
            row["graded_assignments"],
            row["assignment_average"],
            row["last_activity"] or "",
        ])
    return response




