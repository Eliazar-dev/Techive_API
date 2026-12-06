from django.contrib import admin
from django.urls import path, include
from core import views as core
from core import status
from core import academy as ac
from rest_framework.views import exception_handler


def api_exception_handler(exc, context):
    """Always return {"detail": "..."} so the frontend has one error shape."""
    resp = exception_handler(exc, context)
    if resp is not None and isinstance(resp.data, dict) and 'detail' not in resp.data:
        first = next(iter(resp.data.values()), 'Invalid request')
        if isinstance(first, (list, tuple)) and first:
            first = first[0]
        resp.data = {'detail': str(first), 'errors': resp.data}
    return resp


urlpatterns = [
    path('', status.status_page),            # animated "API is running" page
    path('api/health/', status.health),      # JSON used by that page and by uptime monitors
    path('django-admin/', admin.site.urls),  # built-in Django admin (backup tool)
    path('api/auth/', include('accounts.urls')),
    path('api/quotes/', core.QuoteCreate.as_view()),
    path('api/academy/waitlist/', core.WaitlistCreate.as_view()),
    path('api/admin/stats/', core.AdminStats.as_view()),
    path('api/admin/quotes/', core.AdminQuoteList.as_view()),
    path('api/admin/quotes/<int:pk>/', core.AdminQuoteDetail.as_view()),
    path('api/admin/users/', core.AdminUserList.as_view()),
    path('api/admin/users/<int:pk>/', core.AdminUserDetail.as_view()),
    path('api/admin/users/export/', core.AdminUserExport.as_view()),
    path('api/admin/waitlist/', core.AdminWaitlistList.as_view()),
    path('api/admin/waitlist/<int:pk>/', core.AdminWaitlistDetail.as_view()),
    path('api/academy/courses/', core.PublicCourseList.as_view()),
    path('api/academy/courses/<slug:slug>/', ac.PublicCourse.as_view()),
    path('api/academy/me/', ac.AcademyMe.as_view()),
    path('api/academy/learn/<slug:slug>/', ac.Learn.as_view()),
    path('api/academy/lessons/<int:pk>/complete/', ac.CompleteLesson.as_view()),
    path('api/academy/quiz/<slug:slug>/', ac.Quiz.as_view()),
    path('api/academy/quiz-attempts/', ac.QuizAttemptsCSV.as_view()),
    path('api/academy/ratings/<slug:slug>/', ac.CourseRatingView.as_view()),
    path('api/admin/ratings/', ac.AdminRatings.as_view()),
    path('api/admin/ratings/<int:pk>/', ac.AdminRatingDetail.as_view()),
    path('api/tutor/courses/', ac.TutorCourseList.as_view()),
    path('api/tutor/courses/<int:pk>/students/', ac.TutorCourseStudents.as_view()),
    path('api/tutor/courses/<int:pk>/sessions/', ac.TutorCourseSessions.as_view()),
    path('api/tutor/courses/<int:pk>/quiz-attempts/', ac.TutorQuizAttempts.as_view()),
    path('api/tutor/sessions/<int:pk>/attendance/', ac.TutorSessionAttendance.as_view()),
    path('api/tutor/submissions/', ac.TutorSubmissionList.as_view()),
    path('api/tutor/submissions/<int:pk>/', ac.TutorSubmissionDetail.as_view()),
    path('api/tutor/courses/<int:pk>/comments/', ac.TutorCourseComments.as_view()),
    path('api/tutor/courses/<int:pk>/announcements/', ac.TutorAnnouncements.as_view()),
    path('api/academy/lessons/<int:pk>/comments/', ac.LessonComments.as_view()),
    path('api/academy/quiz-attempts/<int:pk>/review/', ac.QuizReview.as_view()),
    path('api/academy/courses/<slug:slug>/announcements/', ac.CourseAnnouncements.as_view()),
    path('api/admin/lessons/<int:lesson_pk>/resources/', ac.AdminLessonResourceList.as_view()),
    path('api/admin/resources/<int:pk>/', ac.AdminLessonResourceDetail.as_view()),
    path('api/admin/resources/<int:pk>/pdf/', ac.LessonResourcePDFUpload.as_view()),
    path('api/academy/resources/<int:pk>/pdf/', ac.LessonResourcePDFDownload.as_view()),
    path('api/academy/lessons/<int:pk>/bookmark/', ac.LessonBookmarkToggle.as_view()),
    path('api/academy/bookmarks/', ac.LessonBookmarkList.as_view()),
    # Certificates
    path('api/admin/certificates/templates/', ac.CertificateTemplateUpload.as_view()),
    path('api/admin/certificates/templates/list/', ac.CertificateTemplateList.as_view()),
    path('api/admin/certificates/codes/', ac.CertificateCodeGenerate.as_view()),
    path('api/admin/certificates/codes/list/', ac.CertificateCodeList.as_view()),
    path('api/academy/certificates/verify/<str:code>/', ac.CertificateVerify.as_view()),
    path('api/academy/certificates/<str:code>/download/', ac.CertificateDownload.as_view()),
    path('api/academy/certificates/<str:code>/email/', ac.CertificateEmail.as_view()),
    path('api/academy/certificates/my-codes/', ac.MyCertificateCodes.as_view()),
    # Tutor content management
    path('api/tutor/courses/<int:course_pk>/lessons/', ac.TutorLessonList.as_view()),
    path('api/tutor/courses/<int:course_pk>/lessons/<int:pk>/', ac.TutorLessonDetail.as_view()),
    path('api/tutor/courses/<int:course_pk>/sessions/', ac.TutorSessionList.as_view()),
    path('api/tutor/courses/<int:course_pk>/sessions/<int:pk>/', ac.TutorSessionDetail.as_view()),
    path('api/tutor/courses/<int:pk>/projects/', ac.TutorProjectList.as_view()),
    path('api/tutor/courses/<int:pk>/projects/<int:project_pk>/', ac.TutorProjectUpdate.as_view()),
    path('api/tutor/courses/<int:pk>/ratings/', ac.TutorRatings.as_view()),
    path('api/tutor/projects/create/', ac.TutorProjectCreate.as_view()),
    path('api/tutor/quiz-questions/create/', ac.TutorQuizQuestionCreate.as_view()),
    path('api/admin/tutors/create/', ac.AdminCreateTutor.as_view()),
    path('api/admin/students/export/', ac.AdminStudentExport.as_view()),
    path('api/admin/sms/blast/', ac.AdminSMSBlast.as_view()),
    path('api/admin/sms/payment-reminders/', ac.AdminSMSPaymentReminders.as_view()),
    path('api/admin/test-email/', ac.AdminTestEmail.as_view()),
    path('api/admin/announcements/', ac.AdminAnnouncementList.as_view()),
    path('api/admin/announcements/<int:pk>/', ac.AdminAnnouncementDetail.as_view()),
    path('api/academy/project/<slug:slug>/', ac.SubmitProject.as_view()),
    path('api/academy/certificate/<slug:slug>/', ac.IssueCertificate.as_view()),
    path('api/certificates/<str:code>/', ac.VerifyCertificate.as_view()),
    path('api/academy/checkin/<str:token>/', ac.CheckIn.as_view()),
    path('api/admin/attendance/', ac.SessionAttendanceList.as_view()),
    path('api/admin/attendance/<int:pk>/', ac.AttendanceVerify.as_view()),
    path('api/academy/referrals/', ac.ReferralView.as_view()),
    path('api/academy/referrals/claim/', ac.ReferralClaim.as_view()),
    path('api/academy/payments/checkout/', ac.Checkout.as_view()),
    path('api/academy/payments/verify/', ac.VerifyPayment.as_view()),
    path('api/academy/payments/webhook/', ac.PaystackWebhook.as_view()),
    path('api/admin/payments/', ac.AdminPaymentList.as_view()),
    path('api/admin/payments/<int:pk>/', ac.AdminPaymentDetail.as_view()),
    path('api/admin/payments/export/', core.AdminPaymentExport.as_view()),
    path('api/admin/projects/', ac.AdminProjectList.as_view()),
    path('api/admin/projects/<int:pk>/', ac.AdminProjectDetail.as_view()),
    path('api/admin/rewards/', ac.AdminRewardList.as_view()),
    path('api/admin/rewards/<int:pk>/', ac.AdminRewardDetail.as_view()),
    path('api/admin/sessions/', ac.AdminSessionList.as_view()),
    path('api/admin/sessions/<int:pk>/', ac.AdminSessionDetail.as_view()),
    path('api/admin/sessions/<int:pk>/notes-pdf/', ac.SessionNotesUpload.as_view()),
    path('api/academy/sessions/<int:pk>/notes/', ac.SessionNotesDownload.as_view()),
    path('api/admin/modules/', ac.AdminModuleList.as_view()),
    path('api/admin/modules/<int:pk>/', ac.AdminModuleDetail.as_view()),
    path('api/admin/lessons/', ac.AdminLessonList.as_view()),
    path('api/admin/lessons/<int:pk>/', ac.AdminLessonDetail.as_view()),
    path('api/admin/questions/', ac.AdminQuestionList.as_view()),
    path('api/admin/questions/<int:pk>/', ac.AdminQuestionDetail.as_view()),
    path('api/admin/quiz-attempts/', ac.AdminQuizAttemptList.as_view()),
    path('api/admin/quiz-attempts/export/', core.AdminQuizAttemptExport.as_view()),
    path('api/admin/quiz-attempts/<int:pk>/', ac.AdminQuizAttemptDetail.as_view()),
    path('api/academy/registrations/', core.MyRegistrations.as_view()),
    path('api/academy/info/', core.AcademyInfo.as_view()),
    path('api/content/<str:page>/', core.PublicContent.as_view()),
    path('api/track/', core.Track.as_view()),
    path('api/admin/courses/', core.AdminCourseList.as_view()),
    path('api/admin/courses/<int:pk>/', core.AdminCourseDetail.as_view()),
    path('api/admin/registrations/', core.AdminRegistrationList.as_view()),
    path('api/admin/registrations/<int:pk>/', core.AdminRegistrationDetail.as_view()),
    path('api/admin/registrations/<int:pk>/delete/', core.AdminRegistrationDelete.as_view()),
    path('api/admin/registrations/bulk-delete/', core.AdminRegistrationBulkDelete.as_view()),
    path('api/admin/registrations/export/', core.AdminRegistrationExport.as_view()),
    path('api/admin/content/<str:page>/', core.AdminContent.as_view()),
    path('api/admin/visitors/', core.AdminVisitorList.as_view()),
]
