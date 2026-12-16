"""Techive Academy: learning, quiz, project, certificate, referrals, Paystack payments, and the staff endpoints for them."""
import json
import logging
import secrets
import uuid

from django.conf import settings
from django.core.mail import send_mail
from django.db import IntegrityError, transaction
from django.db.models import Sum
from django.http import HttpResponse
from django.utils import timezone
from rest_framework import generics, permissions, serializers
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.permissions import IsAdminUser, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts import emails
from . import mpesa_integration
from . import paystack, sms
from .models import (Attendance, AttendanceToken, Certificate, CertificateCode, CertificateTemplate, Course, CourseAnnouncement, CourseRating, CourseRegistration, Lesson, LessonBookmark, LessonComment, LessonProgress, LessonResource, LearningStreak, LiveSession, Module, Payment,
                     ProjectSubmission, QuizAttempt, QuizQuestion, ReferralProfile, ReferralReward)

log = logging.getLogger(__name__)
CODE_CHARS = 'ABCDEFGHJKLMNPQRSTUVWXYZ23456789'  # no 0/O/1/I


class AcademyMe(APIView):
    """Proxy to accounts.Me for academy consistency (profile update)."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        from accounts.views import user_json
        return Response(user_json(request.user))

    def patch(self, request):
        from accounts.views import user_json
        from django.contrib.auth.password_validation import validate_password
        u = request.user
        for f in ('first_name', 'last_name'):
            if f in request.data:
                setattr(u, f, str(request.data[f])[:150].strip())
        if 'phone' in request.data:
            u.phone = str(request.data['phone'])[:40].strip()
        if 'password' in request.data:
            password = str(request.data['password']).strip()
            if len(password) < 8:
                raise ValidationError({'detail': 'Password must be at least 8 characters.'})
            try:
                validate_password(password, u)
            except Exception as e:
                raise ValidationError({'detail': '; '.join(e.messages)})
            u.set_password(password)
        u.save()
        return Response(user_json(u))


def course_by(key):
    qs = Course.objects.filter(is_published=True)
    course = qs.filter(pk=key).first() if str(key).isdigit() else qs.filter(slug=key).first()
    if not course:
        raise NotFound('Course not found.')
    return course


class PublicCourse(APIView):
    permission_classes = []

    def get(self, request, slug):
        from .views import CoursePublicSer
        return Response(CoursePublicSer(course_by(slug)).data)


def registration_for(user, course):
    return CourseRegistration.objects.filter(user=user, course=course).first()


def has_access(user, course):
    """Registered, and paid when the course has a fee."""
    reg = registration_for(user, course)
    if not reg or reg.status == CourseRegistration.Status.DROPPED:
        return None
    if course.needs_payment and reg.payment_status != CourseRegistration.Payment.PAID:
        return None
    return reg


def need_access(user, course):
    reg = has_access(user, course)
    if reg is None:
        if registration_for(user, course):
            raise PermissionDenied({'detail': 'Please pay the course fee to continue.', 'code': 'payment_required'})
        raise PermissionDenied({'detail': 'Please register for this course first.', 'code': 'not_registered'})
    return reg


# ---------------------------------------------------------------- referrals
def make_code(user):
    for _ in range(20):
        code = ''.join(secrets.choice(CODE_CHARS) for _ in range(6))
        if not ReferralProfile.objects.filter(code=code).exists():
            return code
    raise RuntimeError('Could not create a referral code')


def referral_profile(user):
    prof = ReferralProfile.objects.filter(user=user).first()
    if prof:
        return prof
    try:
        with transaction.atomic():
            return ReferralProfile.objects.create(user=user, code=make_code(user))
    except IntegrityError:
        return ReferralProfile.objects.get(user=user)


class ReferralView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        prof = referral_profile(request.user)
        rewards = list(ReferralReward.objects.filter(referrer=request.user).select_related('referred', 'course'))
        total = lambda st: sum(r.amount for r in rewards if r.status == st)  # noqa: E731
        return Response({
            'code': prof.code,
            'link': f'{settings.ACADEMY_URL.rstrip("/")}/?ref={prof.code}',
            'referred_count': ReferralProfile.objects.filter(referred_by=request.user).count(),
            'earned': total('earned'), 'paid': total('paid'),
            'rewards': [{'id': r.id, 'friend': (r.referred.first_name or r.referred.email.split('@')[0]), 'course': r.course.name,
                         'amount': r.amount, 'status': r.status, 'created_at': r.created_at} for r in rewards],
        })


class ReferralClaim(APIView):
    """POST {code}. Remembers who sent this student. Only once, never yourself, and only before your first payment."""
    permission_classes = [IsAuthenticated]

    def post(self, request):
        code = str(request.data.get('code') or '').strip().upper()
        mine = referral_profile(request.user)
        if mine.referred_by_id:
            return Response({'detail': 'ok'})
        owner = ReferralProfile.objects.filter(code=code).select_related('user').first()
        if not owner or owner.user_id == request.user.id:
            return Response({'detail': 'ok'})  # same answer, nothing to learn from probing codes
        if Payment.objects.filter(user=request.user, status=Payment.Status.SUCCESS).exists():
            return Response({'detail': 'ok'})
        mine.referred_by = owner.user
        mine.save(update_fields=['referred_by'])
        return Response({'detail': 'ok'})


# ---------------------------------------------------------------- payments
def record_success(payment, channel=''):
    """Idempotent: safe to call from the webhook, the return page, or both."""
    with transaction.atomic():
        payment = Payment.objects.select_for_update().get(pk=payment.pk)
        if payment.status == Payment.Status.SUCCESS:
            return payment
        payment.status = Payment.Status.SUCCESS
        payment.paid_at = timezone.now()
        if channel:
            payment.channel = channel[:30]
        payment.save()
        if payment.purpose == Payment.Purpose.ENROLLMENT:
            reg, _ = CourseRegistration.objects.get_or_create(user=payment.user, course=payment.course)
            reg.payment_status = CourseRegistration.Payment.PAID
            reg.payment_ref = payment.reference
            reg.save(update_fields=['payment_status', 'payment_ref'])
            prof = ReferralProfile.objects.filter(user=payment.user).select_related('referred_by').first()
            reward = payment.course.referral_reward
            if prof and prof.referred_by_id and reward:
                ReferralReward.objects.get_or_create(referred=payment.user, course=payment.course,
                                                     defaults={'referrer': prof.referred_by, 'amount': reward})
    emails.send_payment_receipt(payment)
    return payment


class Checkout(APIView):
    permission_classes = [IsAuthenticated]
    throttle_scope = 'pay'

    def post(self, request):
        course = course_by(request.data.get('course'))
        purpose = request.data.get('purpose')
        method = request.data.get('method', 'paystack')  # 'paystack' or 'mpesa'
        if purpose not in (Payment.Purpose.ENROLLMENT, Payment.Purpose.CERTIFICATE):
            raise ValidationError({'detail': 'Invalid request.'})
        if method not in ('paystack', 'mpesa'):
            raise ValidationError({'detail': 'Invalid payment method.'})
        reg = registration_for(request.user, course)
        if purpose == 'enrollment':
            if not course.needs_payment:
                raise ValidationError({'detail': 'This course is free to join.'})
            if course.status != Course.Status.OPEN and not reg:
                raise ValidationError({'detail': 'This course is not open for registration yet.'})
            if reg and reg.payment_status == CourseRegistration.Payment.PAID:
                raise ValidationError({'detail': 'You have already paid for this course.'})
            amount = course.price
        else:
            need_access(request.user, course)
            if not course.certificate_fee:
                raise ValidationError({'detail': 'The certificate for this course is free.'})
            if Payment.objects.filter(user=request.user, course=course, purpose='certificate', status='success').exists():
                raise ValidationError({'detail': 'You have already paid for this certificate.'})
            amount = course.certificate_fee
        if not reg:
            reg = CourseRegistration.objects.create(user=request.user, course=course)
        ref = f'TCH-{uuid.uuid4().hex[:14].upper()}'
        if method == 'mpesa':
            if not mpesa_integration.configured():
                raise PermissionDenied({'detail': 'M-Pesa payments are not available yet.'})
            phone = request.data.get('phone', '').strip()
            if not phone:
                raise ValidationError({'detail': 'Phone number is required for M-Pesa payment.'})
            try:
                data = mpesa_integration.stk_push(phone, amount, ref, f'{course.name} {purpose}')
            except mpesa_integration.MpesaError as e:
                raise ValidationError({'detail': str(e)})
            Payment.objects.create(user=request.user, course=course, purpose=purpose, amount=amount,
                                   currency='KES', reference=ref, channel='mpesa',
                                   mpesa_checkout_id=data.get('CheckoutRequestID', ''))
            return Response({'checkout_id': data.get('CheckoutRequestID'), 'reference': ref,
                             'message': 'M-Pesa STK Push sent to your phone. Check your phone and enter PIN.'})
        if not paystack.configured():
            raise PermissionDenied({'detail': 'Online payments are not available yet. Please contact us.'})
        callback = settings.ACADEMY_URL.rstrip('/') + '/pay/return'
        try:
            data = paystack.initialize(request.user.email, amount, ref, callback,
                                       {'course': course.slug, 'purpose': purpose, 'user': request.user.id, 'method': 'paystack'})
        except paystack.PaystackError as e:
            raise ValidationError({'detail': str(e)})
        Payment.objects.create(user=request.user, course=course, purpose=purpose, amount=amount,
                               currency=settings.PAYSTACK_CURRENCY, reference=ref, channel='paystack')
        return Response({'authorization_url': data['authorization_url'], 'reference': ref})


def settle(payment, data):
    """Apply Paystack's verified transaction data to our payment."""
    status = data.get('status')
    if status == 'success':
        if data.get('amount') != payment.amount * 100 or (data.get('currency') or payment.currency) != payment.currency:
            log.error('Payment %s amount/currency mismatch: %s', payment.reference, data)
            return payment
        return record_success(payment, data.get('channel', ''))
    if status in ('failed', 'abandoned', 'reversed') and payment.status == Payment.Status.PENDING:
        payment.status = Payment.Status.FAILED
        payment.save(update_fields=['status'])
    return payment


class VerifyPayment(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        payment = Payment.objects.filter(reference=request.query_params.get('reference', ''), user=request.user).select_related('course').first()
        if not payment:
            raise NotFound('Payment not found.')
        if payment.status == Payment.Status.PENDING:
            try:
                payment = settle(payment, paystack.verify(payment.reference))
            except paystack.PaystackError:
                pass  # still pending; the webhook may confirm it
        return Response({'status': payment.status, 'purpose': payment.purpose, 'course': payment.course.slug, 'amount': payment.amount})


class PaystackWebhook(APIView):
    authentication_classes = []
    permission_classes = []

    def post(self, request):
        if not paystack.valid_signature(request.body, request.META.get('HTTP_X_PAYSTACK_SIGNATURE', '')):
            return Response({'detail': 'Invalid signature.'}, status=400)
        try:
            event = json.loads(request.body.decode())
        except ValueError:
            return Response({'detail': 'Bad request.'}, status=400)
        data = event.get('data') or {}
        if event.get('event') == 'charge.success':
            payment = Payment.objects.filter(reference=data.get('reference', '')).first()
            if payment:
                settle(payment, {**data, 'status': 'success'})
        return Response({'detail': 'ok'})


# ---------------------------------------------------------------- learning
def lesson_json(lesson, done, locked):
    out = {'id': lesson.id, 'title': lesson.title, 'kind': lesson.kind, 'done': lesson.id in done}
    if not locked:
        out.update(video_url=lesson.video_url, body=lesson.body, file_url=lesson.file_url,
                   resources=[{'id': r.id, 'title': r.title, 'has_pdf': bool(r.pdf)} for r in lesson.resources.all()])
    return out


def cert_state(user, course, reg):
    questions = course.questions.count()
    quiz_ok = (not questions) or QuizAttempt.objects.filter(user=user, course=course, passed=True).exists()
    project = ProjectSubmission.objects.filter(user=user, course=course).first()
    project_ok = (not course.project_brief) or bool(project and project.status == 'approved')
    fee_ok = (not course.certificate_fee) or Payment.objects.filter(user=user, course=course, purpose='certificate', status='success').exists()
    # Attendance check
    total_sessions = course.sessions.count()
    if course.min_attendance > 0 and total_sessions > 0:
        attended = Attendance.objects.filter(user=user, session__course=course, verified=True).count()
        attendance_rate = round(100 * attended / total_sessions)
        attendance_ok = attendance_rate >= course.min_attendance
    else:
        attendance_rate = 100
        attendance_ok = True
    cert = Certificate.objects.filter(user=user, course=course).first()
    return {
        'quiz_passed': quiz_ok, 'project_approved': project_ok, 'fee': course.certificate_fee, 'fee_paid': fee_ok,
        'attendance_rate': attendance_rate, 'attendance_ok': attendance_ok,
        'eligible': bool(reg and quiz_ok and project_ok and fee_ok and attendance_ok), 'code': cert.code if cert else None,
        'issued_at': cert.issued_at if cert else None,
    }


class Learn(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, slug):
        course = course_by(slug)
        reg = registration_for(request.user, course)
        if not reg:
            raise PermissionDenied({'detail': 'Please register for this course first.', 'code': 'not_registered'})
        locked = has_access(request.user, course) is None
        done = set(LessonProgress.objects.filter(user=request.user, lesson__module__course=course).values_list('lesson_id', flat=True))
        # Update learning streak
        streak, _ = LearningStreak.objects.get_or_create(user=request.user)
        streak.update_streak()
        # Module progress calculation
        modules_data = []
        for m in course.modules.prefetch_related('lessons'):
            module_lessons = list(m.lessons.all())
            module_done = sum(1 for l in module_lessons if l.id in done)
            modules_data.append({
                'id': m.id,
                'title': m.title,
                'lessons': [lesson_json(les, done, locked) for les in module_lessons],
                'progress': round(100 * module_done / len(module_lessons)) if module_lessons else 0,
                'completed': module_done,
                'total': len(module_lessons)
            })
        sessions = [{'id': s.id, 'title': s.title, 'starts_at': s.starts_at, 'notes': s.notes,
                     'meet_url': '' if locked else s.meet_url, 'recording_url': '' if locked else s.recording_url,
                     'has_notes_pdf': bool(s.notes_pdf)}
                    for s in course.sessions.filter(hidden=False)]
        best = QuizAttempt.objects.filter(user=request.user, course=course).order_by('-score').first()
        project = ProjectSubmission.objects.filter(user=request.user, course=course).first()
        nxt = course.next_course if course.next_course and course.next_course.is_published else None
        # User's bookmarks for this course
        bookmarked_lesson_ids = set(LessonBookmark.objects.filter(user=request.user, lesson__module__course=course).values_list('lesson_id', flat=True))
        return Response({
            'course': {'id': course.id, 'name': course.name, 'slug': course.slug, 'description': course.description, 'duration': course.duration,
                       'tutor': course.tutor, 'price': course.price, 'certificate_fee': course.certificate_fee,
                       'project_title': course.project_title, 'project_brief': course.project_brief, 'project_requirements': course.project_requirements,
                       'rules': course.rules, 'payment_plan': course.payment_plan},
            'registration': {'id': reg.id, 'status': reg.status, 'progress': reg.progress, 'progress_note': reg.progress_note, 'payment_status': reg.payment_status},
            'locked': locked, 'modules': modules_data, 'sessions': sessions,
            'announcements': AnnouncementSer(course.announcements.select_related('author')[:10], many=True).data,
            'quiz': {'count': course.questions.count(), 'best': best.score if best else None, 'passed': bool(best and best.passed), 'pass_mark': course.quiz_pass_mark,
                     'max_attempts': course.quiz_max_attempts, 'time_limit': course.quiz_time_limit,
                     'attempts_used': QuizAttempt.objects.filter(user=request.user, course=course).count(),
                     'attempts': [{'id': a.id, 'score': a.score, 'passed': a.passed, 'date': a.created_at}
                                  for a in QuizAttempt.objects.filter(user=request.user, course=course).order_by('-created_at')[:10]]},
            'project': ({'status': project.status, 'link': project.link, 'notes': project.notes, 'feedback': project.feedback} if project else None),
            'certificate': cert_state(request.user, course, None if locked else reg),
            'next_course': ({'name': nxt.name, 'slug': nxt.slug, 'price': nxt.price, 'status': nxt.status} if nxt else None),
            'streak': {'current': streak.current_streak, 'longest': streak.longest_streak},
            'bookmarked_lessons': list(bookmarked_lesson_ids),
        })


class CompleteLesson(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, pk):
        lesson = Lesson.objects.filter(pk=pk, module__course__is_published=True).select_related('module__course').first()
        if not lesson:
            raise NotFound('Lesson not found.')
        course = lesson.module.course
        reg = need_access(request.user, course)
        LessonProgress.objects.get_or_create(user=request.user, lesson=lesson)
        total = Lesson.objects.filter(module__course=course).count()
        done = LessonProgress.objects.filter(user=request.user, lesson__module__course=course).count()
        reg.progress = min(100, round(100 * done / total)) if total else reg.progress
        if reg.status == CourseRegistration.Status.REGISTERED:
            reg.status = CourseRegistration.Status.ACTIVE
        reg.save(update_fields=['progress', 'status'])
        return Response({'progress': reg.progress, 'lesson': lesson.id})


class Quiz(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, slug):
        course = course_by(slug)
        need_access(request.user, course)
        return Response({'pass_mark': course.quiz_pass_mark,
                         'questions': [{'id': q.id, 'text': q.text, 'options': q.options} for q in course.questions.all()]})

    def post(self, request, slug):
        course = course_by(slug)
        need_access(request.user, course)
        qs = list(course.questions.all())
        if not qs:
            raise ValidationError({'detail': 'This course has no quiz.'})
        answers = request.data.get('answers')
        if not isinstance(answers, dict):
            raise ValidationError({'detail': 'Please answer the questions.'})
        correct = sum(1 for q in qs if str(answers.get(str(q.id))) == str(q.correct))
        score = round(100 * correct / len(qs))
        passed = score >= course.quiz_pass_mark
        if course.quiz_max_attempts:
            used = QuizAttempt.objects.filter(user=request.user, course=course).count()
            if used >= course.quiz_max_attempts:
                raise ValidationError({'detail': f'You have used all {course.quiz_max_attempts} quiz attempts.'})
        QuizAttempt.objects.create(user=request.user, course=course, score=score, passed=passed,
                                   answers={str(k): v for k, v in answers.items()})
        attempt = QuizAttempt.objects.filter(user=request.user, course=course).order_by('-id').first()
        return Response({'score': score, 'passed': passed, 'correct': correct, 'total': len(qs), 'pass_mark': course.quiz_pass_mark,
                         'attempt_id': attempt.id if attempt else None})


class CourseRatingView(APIView):
    """GET: public list + average. POST: registered student submits/updates their rating."""

    def get(self, request, slug):
        course = course_by(slug)
        ratings = CourseRating.objects.filter(course=course).select_related('user')
        avg = round(sum(r.rating for r in ratings) / ratings.count(), 1) if ratings.exists() else None
        return Response({
            'average': avg, 'count': ratings.count(),
            'mine': ({'rating': r.rating, 'comment': r.comment} if request.user.is_authenticated and (r := ratings.filter(user=request.user).first()) else None),
            'items': [{'name': f'{r.user.first_name} {r.user.last_name}'.strip() or r.user.email.split('@')[0],
                       'rating': r.rating, 'comment': r.comment, 'date': r.created_at} for r in ratings[:50]],
        })

    def post(self, request, slug):
        course = course_by(slug)
        reg = registration_for(request.user, course)
        if not reg:
            raise PermissionDenied({'detail': 'Register for this course to leave a rating.'})
        try:
            stars = int(request.data.get('rating'))
        except (TypeError, ValueError):
            stars = 0
        if not 1 <= stars <= 5:
            raise ValidationError({'detail': 'Rating must be 1 to 5 stars.'})
        comment = str(request.data.get('comment') or '').strip()[:1000]
        CourseRating.objects.update_or_create(user=request.user, course=course, defaults={'rating': stars, 'comment': comment})
        return Response({'detail': 'Thanks for your rating!'})


class AdminRatings(generics.ListAPIView):
    permission_classes = [IsAdminUser]
    queryset = CourseRating.objects.select_related('user', 'course').order_by('-created_at')
    pagination_class = None

    def list(self, request, *args, **kwargs):
        qs = self.get_queryset()
        if cid := request.query_params.get('course'):
            qs = qs.filter(course_id=cid)
        return Response([{
            'id': r.id, 'rating': r.rating, 'comment': r.comment, 'date': r.created_at,
            'student': f'{r.user.first_name} {r.user.last_name}'.strip() or r.user.email,
            'email': r.user.email, 'course': r.course.name, 'course_id': r.course.id,
        } for r in qs[:500]])


class AdminRatingDetail(generics.DestroyAPIView):
    permission_classes = [IsAdminUser]
    queryset = CourseRating.objects.all()


class QuizAttemptsCSV(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        import csv
        attempts = QuizAttempt.objects.filter(user=request.user).select_related('course').order_by('-created_at')
        resp = HttpResponse(content_type='text/csv')
        resp['Content-Disposition'] = 'attachment; filename="my-quiz-results.csv"'
        w = csv.writer(resp)
        w.writerow(['Date', 'Course', 'Score %', 'Result'])
        for a in attempts:
            w.writerow([a.created_at.strftime('%Y-%m-%d %H:%M'), a.course.name, a.score, 'Passed' if a.passed else 'Failed'])
        return resp


class SubmitProject(APIView):
    permission_classes = [IsAuthenticated]
    throttle_scope = 'academy'

    def post(self, request, slug):
        course = course_by(slug)
        need_access(request.user, course)
        link = str(request.data.get('link') or '').strip()[:500]
        notes = str(request.data.get('notes') or '').strip()[:3000]
        if not link and not notes:
            raise ValidationError({'detail': 'Please add a link to your project or some notes.'})
        if link and not link.lower().startswith(('http://', 'https://')):
            raise ValidationError({'detail': 'The link must start with http:// or https://'})
        sub, created = ProjectSubmission.objects.get_or_create(user=request.user, course=course, defaults={'link': link, 'notes': notes})
        if sub.status == 'approved':
            raise ValidationError({'detail': 'Your project is already approved.'})
        if not created:
            sub.link, sub.notes, sub.status, sub.feedback = link, notes, 'pending', ''
            sub.save()
        try:
            send_mail(f'Project submitted: {course.name}', f'{request.user.email} submitted a project for {course.name}.\n{link}\n{notes}',
                      settings.DEFAULT_FROM_EMAIL, [settings.TEAM_EMAIL], fail_silently=True)
        except Exception:
            log.exception('Team notice failed')
        return Response({'status': sub.status})


def new_cert_code():
    for _ in range(20):
        raw = ''.join(secrets.choice(CODE_CHARS) for _ in range(8))
        code = f'TCH-{raw[:4]}-{raw[4:]}'
        if not Certificate.objects.filter(code=code).exists():
            return code
    raise RuntimeError('Could not create a certificate code')


class IssueCertificate(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, slug):
        course = course_by(slug)
        reg = need_access(request.user, course)
        state = cert_state(request.user, course, reg)
        if state['code']:
            return Response(state)
        if not state['eligible']:
            raise ValidationError({'detail': 'Finish the quiz, the project and the certificate payment first.', 'state': state})
        name = f'{request.user.first_name} {request.user.last_name}'.strip() or request.user.email
        cert = Certificate.objects.create(user=request.user, course=course, code=new_cert_code(), name=name)
        reg.status, reg.progress = CourseRegistration.Status.COMPLETED, 100
        reg.save(update_fields=['status', 'progress'])
        emails.send_certificate(cert)
        return Response(cert_state(request.user, course, reg), status=201)


class VerifyCertificate(APIView):
    permission_classes = []
    throttle_scope = 'academy'

    def get(self, request, code):
        cert = Certificate.objects.filter(code=code.upper().strip()).select_related('course').first()
        if not cert:
            raise NotFound('No certificate found with this code.')
        return Response({'valid': True, 'name': cert.name, 'course': cert.course.name, 'issued_at': cert.issued_at, 'code': cert.code})


# ---------------------------------------------------------------- attendance
class CheckIn(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, token):
        token_obj = AttendanceToken.objects.filter(token=token, expires_at__gt=timezone.now()).select_related('session__course').first()
        if not token_obj:
            raise NotFound('Invalid or expired check-in link.')
        session = token_obj.session
        course = session.course
        reg = registration_for(request.user, course)
        if not reg:
            raise PermissionDenied({'detail': 'You are not registered for this course.'})
        att, created = Attendance.objects.get_or_create(user=request.user, session=session, defaults={'verified': False})
        return Response({'detail': 'Checked in successfully.', 'session': session.title, 'course': course.name})


class AttendanceAdminSer(serializers.ModelSerializer):
    email = serializers.EmailField(source='user.email', read_only=True)
    name = serializers.SerializerMethodField()

    class Meta:
        model = Attendance
        fields = ['id', 'user', 'email', 'name', 'session', 'checked_in_at', 'verified', 'verification_method']

    def get_name(self, o):
        return f'{o.user.first_name} {o.user.last_name}'.strip() or o.user.email


class SessionAttendanceList(generics.ListAPIView):
    permission_classes = [IsAdminUser]
    serializer_class = AttendanceAdminSer

    def get_queryset(self):
        session_id = self.request.query_params.get('session')
        qs = Attendance.objects.select_related('user', 'session').all()
        if session_id:
            qs = qs.filter(session_id=session_id)
        return qs


class AttendanceVerifySer(serializers.ModelSerializer):
    class Meta:
        model = Attendance
        fields = ['id', 'verified', 'verification_method']


class AttendanceVerify(generics.UpdateAPIView):
    permission_classes = [IsAdminUser]
    serializer_class = AttendanceVerifySer
    queryset = Attendance.objects.all()


# ---------------------------------------------------------------- staff
class ProjectAdminSer(serializers.ModelSerializer):
    email = serializers.EmailField(source='user.email', read_only=True)
    name = serializers.SerializerMethodField()
    course_name = serializers.CharField(source='course.name', read_only=True)

    class Meta:
        model = ProjectSubmission
        fields = ['id', 'email', 'name', 'course_name', 'link', 'notes', 'status', 'feedback', 'updated_at']
        read_only_fields = ['id', 'email', 'name', 'course_name', 'link', 'notes', 'updated_at']

    def get_name(self, o):
        return f'{o.user.first_name} {o.user.last_name}'.strip()


class AdminProjectList(generics.ListAPIView):
    permission_classes = [IsAdminUser]
    serializer_class = ProjectAdminSer

    def get_queryset(self):
        qs = ProjectSubmission.objects.select_related('user', 'course')
        st = self.request.query_params.get('status')
        if st:
            qs = qs.filter(status=st)
        course_id = self.request.query_params.get('course')
        if course_id:
            qs = qs.filter(course_id=course_id)
        return qs


class AdminProjectDetail(generics.RetrieveUpdateAPIView):
    permission_classes = [IsAdminUser]
    serializer_class = ProjectAdminSer
    queryset = ProjectSubmission.objects.select_related('user', 'course')
    http_method_names = ['get', 'patch', 'head', 'options']


class PaymentAdminSer(serializers.ModelSerializer):
    email = serializers.EmailField(source='user.email', read_only=True)
    course_name = serializers.CharField(source='course.name', read_only=True)

    class Meta:
        model = Payment
        fields = ['id', 'email', 'course_name', 'purpose', 'amount', 'currency', 'reference', 'status', 'channel', 'created_at', 'paid_at']


class AdminPaymentList(generics.ListAPIView):
    permission_classes = [IsAdminUser]
    serializer_class = PaymentAdminSer

    def get_queryset(self):
        qs = Payment.objects.select_related('user', 'course')
        st = self.request.query_params.get('status')
        return qs.filter(status=st) if st else qs


class AdminPaymentDetail(generics.DestroyAPIView):
    permission_classes = [IsAdminUser]
    queryset = Payment.objects.all()


class RewardAdminSer(serializers.ModelSerializer):
    referrer_email = serializers.EmailField(source='referrer.email', read_only=True)
    friend_email = serializers.EmailField(source='referred.email', read_only=True)
    course_name = serializers.CharField(source='course.name', read_only=True)

    class Meta:
        model = ReferralReward
        fields = ['id', 'referrer_email', 'friend_email', 'course_name', 'amount', 'status', 'created_at', 'paid_at']
        read_only_fields = ['id', 'referrer_email', 'friend_email', 'course_name', 'amount', 'created_at', 'paid_at']


class AdminRewardList(generics.ListAPIView):
    permission_classes = [IsAdminUser]
    serializer_class = RewardAdminSer
    queryset = ReferralReward.objects.select_related('referrer', 'referred', 'course')


class AdminRewardDetail(generics.RetrieveUpdateAPIView):
    permission_classes = [IsAdminUser]
    serializer_class = RewardAdminSer
    queryset = ReferralReward.objects.select_related('referrer', 'referred', 'course')
    http_method_names = ['get', 'patch', 'head', 'options']

    def perform_update(self, serializer):
        obj = serializer.save()
        obj.paid_at = timezone.now() if obj.status == 'paid' else None
        obj.save(update_fields=['paid_at'])


class SessionSer(serializers.ModelSerializer):
    course_name = serializers.CharField(source='course.name', read_only=True)
    attendance_count = serializers.SerializerMethodField()
    verified_count = serializers.SerializerMethodField()
    attendance_pct = serializers.SerializerMethodField()
    checkin_url = serializers.SerializerMethodField()

    class Meta:
        model = LiveSession
        fields = ['id', 'course', 'course_name', 'title', 'starts_at', 'meet_url', 'notes', 'recording_url', 'attendance_count', 'verified_count', 'attendance_pct', 'checkin_url', 'archived', 'hidden', 'has_notes_pdf']

    has_notes_pdf = serializers.SerializerMethodField()

    def get_has_notes_pdf(self, obj):
        return bool(obj.notes_pdf)

    def get_attendance_count(self, obj):
        return obj.attendances.count()

    def get_verified_count(self, obj):
        return obj.attendances.filter(verified=True).count()

    def get_attendance_pct(self, obj):
        total = CourseRegistration.objects.filter(course=obj.course).exclude(status='dropped').count()
        if not total:
            return 0
        return round(100 * obj.attendances.filter(verified=True).count() / total)

    def get_checkin_url(self, obj):
        # Generate or get existing token for this session
        token = obj.tokens.first()
        if not token or token.expires_at < timezone.now():
            # Create new token if expired or doesn't exist
            expires = obj.starts_at + timezone.timedelta(hours=2)
            token = AttendanceToken.objects.create(session=obj, token=secrets.token_urlsafe(32), expires_at=expires)
        base_url = getattr(settings, 'ACADEMY_URL', 'https://academy.techiveitsolution.co.ke')
        return f'{base_url}/checkin/{token.token}'


class AdminSessionList(generics.ListCreateAPIView):
    permission_classes = [IsAdminUser]
    serializer_class = SessionSer

    def get_queryset(self):
        qs = LiveSession.objects.select_related('course').order_by('-starts_at')
        if self.request.query_params.get('archived') != '1':
            qs = qs.filter(archived=False)
        return qs


class AdminSessionDetail(generics.RetrieveUpdateDestroyAPIView):
    permission_classes = [IsAdminUser]
    serializer_class = SessionSer
    queryset = LiveSession.objects.select_related('course')

    def perform_destroy(self, instance):
        # Archive instead of hard-delete so attendance records are preserved
        instance.archived = True
        instance.save(update_fields=['archived'])


class SessionNotesUpload(APIView):
    permission_classes = [IsAdminUser]
    MAX_BYTES = 3 * 1024 * 1024  # ~4MB base64 → fits serverless body limits

    def post(self, request, pk):
        import base64
        session = LiveSession.objects.filter(pk=pk).first()
        if not session:
            raise NotFound('Session not found.')
        name = str(request.data.get('name') or 'notes.pdf')[:200]
        raw = request.data.get('data') or ''
        try:
            blob = base64.b64decode(raw, validate=True)
        except Exception:
            raise ValidationError({'detail': 'Invalid file data.'})
        if len(blob) > self.MAX_BYTES:
            raise ValidationError({'detail': 'File too large — keep the PDF under 3MB.'})
        session.notes_pdf = blob
        session.notes_pdf_name = name
        session.save(update_fields=['notes_pdf', 'notes_pdf_name'])
        return Response({'detail': 'Notes uploaded.', 'name': name})

    def delete(self, request, pk):
        session = LiveSession.objects.filter(pk=pk).first()
        if not session:
            raise NotFound('Session not found.')
        session.notes_pdf = None
        session.notes_pdf_name = ''
        session.save(update_fields=['notes_pdf', 'notes_pdf_name'])
        return Response({'detail': 'Notes removed.'})


class SessionNotesDownload(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, pk):
        session = LiveSession.objects.filter(pk=pk).first()
        if not session or not session.notes_pdf:
            raise NotFound('No notes for this session.')
        reg = registration_for(request.user, session.course)
        if not reg:
            raise PermissionDenied({'detail': 'You are not registered for this course.'})
        resp = HttpResponse(bytes(session.notes_pdf), content_type='application/pdf')
        fname = session.notes_pdf_name or f'notes-session-{session.id}.pdf'
        resp['Content-Disposition'] = f'inline; filename="{fname}"'
        return resp


def payment_stats():
    ok = Payment.objects.filter(status='success')
    return {
        'payments_total': ok.count(),
        'revenue_total': ok.aggregate(t=Sum('amount'))['t'] or 0,
        'rewards_owed': ReferralReward.objects.filter(status='earned').aggregate(t=Sum('amount'))['t'] or 0,
        'projects_waiting': ProjectSubmission.objects.filter(status='pending').count(),
    }


# ---------------------------------------------------------------- staff: content management (modules, lessons, questions)
class ModuleSer(serializers.ModelSerializer):
    class Meta:
        model = Module
        fields = ['id', 'course', 'title', 'order']


class LessonResourceMiniSer(serializers.ModelSerializer):
    has_pdf = serializers.SerializerMethodField()

    class Meta:
        model = LessonResource
        fields = ['id', 'title', 'has_pdf']

    def get_has_pdf(self, obj):
        return bool(obj.pdf)


class LessonSer(serializers.ModelSerializer):
    resources = LessonResourceMiniSer(many=True, read_only=True)

    class Meta:
        model = Lesson
        fields = ['id', 'module', 'title', 'kind', 'video_url', 'body', 'file_url', 'order', 'resources']


class QuestionSer(serializers.ModelSerializer):
    class Meta:
        model = QuizQuestion
        fields = ['id', 'course', 'text', 'options', 'correct', 'order']

    def validate_options(self, v):
        if not isinstance(v, list) or not 2 <= len(v) <= 6:
            raise ValidationError('Options must be a list of 2 to 6 items.')
        if not all(isinstance(x, str) and x.strip() for x in v):
            raise ValidationError('Each option must be a non-empty string.')
        return v

    def validate(self, data):
        options = data.get('options', [])
        correct = data.get('correct', 0)
        if isinstance(options, list) and (not isinstance(correct, int) or not 0 <= correct < len(options)):
            raise ValidationError({'correct': '"correct" must be the index of the right option in "options".'})
        return data


class AdminModuleList(generics.ListCreateAPIView):
    permission_classes = [IsAdminUser]
    serializer_class = ModuleSer
    pagination_class = None

    def get_queryset(self):
        qs = Module.objects.all()
        course_id = self.request.query_params.get('course')
        if course_id:
            qs = qs.filter(course_id=course_id)
        return qs


class AdminModuleDetail(generics.RetrieveUpdateDestroyAPIView):
    permission_classes = [IsAdminUser]
    serializer_class = ModuleSer
    queryset = Module.objects.all()


class AdminLessonList(generics.ListCreateAPIView):
    permission_classes = [IsAdminUser]
    serializer_class = LessonSer
    pagination_class = None

    def get_queryset(self):
        qs = Lesson.objects.all()
        course_id = self.request.query_params.get('course')
        if course_id:
            qs = qs.filter(module__course_id=course_id)
        return qs


class AdminLessonDetail(generics.RetrieveUpdateDestroyAPIView):
    permission_classes = [IsAdminUser]
    serializer_class = LessonSer
    queryset = Lesson.objects.all()


class AdminQuestionList(generics.ListCreateAPIView):
    permission_classes = [IsAdminUser]
    serializer_class = QuestionSer
    pagination_class = None

    def get_queryset(self):
        qs = QuizQuestion.objects.all()
        course_id = self.request.query_params.get('course')
        if course_id:
            qs = qs.filter(course_id=course_id)
        return qs


class AdminQuestionDetail(generics.RetrieveUpdateDestroyAPIView):
    permission_classes = [IsAdminUser]
    serializer_class = QuestionSer
    queryset = QuizQuestion.objects.all()


class QuizAttemptSer(serializers.ModelSerializer):
    email = serializers.EmailField(source='user.email', read_only=True)
    name = serializers.SerializerMethodField()
    course_name = serializers.CharField(source='course.name', read_only=True)

    class Meta:
        model = QuizAttempt
        fields = ['id', 'email', 'name', 'course_name', 'score', 'passed', 'created_at']

    def get_name(self, obj):
        return f'{obj.user.first_name} {obj.user.last_name}'.strip() or obj.user.email


class AdminQuizAttemptList(generics.ListAPIView):
    permission_classes = [IsAdminUser]
    serializer_class = QuizAttemptSer
    queryset = QuizAttempt.objects.select_related('user', 'course').order_by('-created_at')

    def get_queryset(self):
        qs = super().get_queryset()
        course_id = self.request.query_params.get('course')
        if course_id:
            qs = qs.filter(course_id=course_id)
        return qs


class AdminQuizAttemptDetail(generics.DestroyAPIView):
    permission_classes = [IsAdminUser]
    queryset = QuizAttempt.objects.all()


# ---------------------------------------------------------------- tutors
def tutor_course_or_404(user, pk):
    course = Course.objects.filter(tutor_users=user, pk=pk).first()
    if not course:
        raise NotFound({'detail': 'Course not found.'})
    return course


class IsTutor(permissions.BasePermission):
    def has_permission(self, request, view):
        u = request.user
        return bool(u and u.is_authenticated and u.taught_courses.exists())


# Tutor content management — scoped to tutor's courses
class TutorLessonList(generics.ListCreateAPIView):
    permission_classes = [IsTutor]
    serializer_class = LessonSer
    pagination_class = None

    def get_queryset(self):
        course = tutor_course_or_404(self.request.user, self.kwargs['course_pk'])
        return Lesson.objects.filter(module__course=course).select_related('module')

    def perform_create(self, serializer):
        course = tutor_course_or_404(self.request.user, self.kwargs['course_pk'])
        module_id = self.request.data.get('module')
        module = Module.objects.filter(pk=module_id, course=course).first()
        if not module:
            raise ValidationError({'detail': 'Invalid module for this course.'})
        serializer.save(module=module)


class TutorLessonDetail(generics.RetrieveUpdateDestroyAPIView):
    permission_classes = [IsTutor]
    serializer_class = LessonSer

    def get_queryset(self):
        course = tutor_course_or_404(self.request.user, self.kwargs['course_pk'])
        return Lesson.objects.filter(module__course=course)


class TutorSessionList(generics.ListCreateAPIView):
    permission_classes = [IsTutor]
    serializer_class = SessionSer
    pagination_class = None

    def get_queryset(self):
        course = tutor_course_or_404(self.request.user, self.kwargs['course_pk'])
        return LiveSession.objects.filter(course=course)

    def perform_create(self, serializer):
        course = tutor_course_or_404(self.request.user, self.kwargs['course_pk'])
        serializer.save(course=course)


class TutorSessionDetail(generics.RetrieveUpdateDestroyAPIView):
    permission_classes = [IsTutor]
    serializer_class = SessionSer

    def get_queryset(self):
        course = tutor_course_or_404(self.request.user, self.kwargs['course_pk'])
        return LiveSession.objects.filter(course=course)


class TutorProjectList(APIView):
    permission_classes = [IsTutor]

    def get(self, request, pk):
        course = tutor_course_or_404(request.user, pk)
        projects = ProjectSubmission.objects.filter(course=course).select_related('user').order_by('-submitted_at')
        return Response([{
            'id': p.id, 'student': f'{p.user.first_name} {p.user.last_name}'.strip() or p.user.email,
            'email': p.user.email, 'link': p.link, 'notes': p.notes, 'status': p.status,
            'feedback': p.feedback, 'submitted_at': p.submitted_at
        } for p in projects])


class TutorProjectUpdate(APIView):
    permission_classes = [IsTutor]

    def patch(self, request, pk):
        course = tutor_course_or_404(request.user, pk)
        project = ProjectSubmission.objects.filter(pk=self.kwargs.get('project_pk'), course=course).first()
        if not project:
            raise NotFound('Project not found.')
        status = request.data.get('status')
        feedback = request.data.get('feedback', '')
        if status in ['pending', 'approved', 'changes']:
            project.status = status
        if 'feedback' in request.data:
            project.feedback = feedback
        project.reviewed_by = request.user
        project.reviewed_at = timezone.now()
        project.save()
        return Response({'detail': 'Updated.'})


class TutorRatings(APIView):
    permission_classes = [IsTutor]

    def get(self, request, pk):
        course = tutor_course_or_404(request.user, pk)
        ratings = CourseRating.objects.filter(course=course).select_related('user').order_by('-created_at')
        return Response([{
            'id': r.id, 'student': f'{r.user.first_name} {r.user.last_name}'.strip() or r.user.email,
            'email': r.user.email, 'rating': r.rating, 'comment': r.comment, 'created_at': r.created_at
        } for r in ratings])


class TutorCourseList(APIView):
    permission_classes = [IsTutor]

    def get(self, request):
        out = []
        for c in Course.objects.filter(tutor_users=request.user).order_by('order', 'name'):
            regs = list(CourseRegistration.objects.filter(course=c).exclude(status='dropped'))
            out.append({
                'id': c.id, 'name': c.name, 'slug': c.slug, 'status': c.status,
                'students': len(regs),
                'avg_progress': round(sum(r.progress for r in regs) / len(regs)) if regs else 0,
                'pending_submissions': ProjectSubmission.objects.filter(course=c, status='pending').count(),
            })
        return Response(out)


class TutorCourseStudents(APIView):
    permission_classes = [IsTutor]

    def get(self, request, pk):
        course = tutor_course_or_404(request.user, pk)
        regs = CourseRegistration.objects.filter(course=course).select_related('user').exclude(status='dropped')
        items = []
        for r in regs:
            best = QuizAttempt.objects.filter(user=r.user, course=course).order_by('-score').first()
            items.append({
                'id': r.id, 'name': f'{r.user.first_name} {r.user.last_name}'.strip() or r.user.email,
                'email': r.user.email, 'phone': r.user.phone, 'status': r.status,
                'payment_status': r.payment_status, 'progress': r.progress,
                'best_quiz': best.score if best else None, 'quiz_passed': best.passed if best else False,
            })
        return Response(items)


class TutorCourseSessions(APIView):
    permission_classes = [IsTutor]

    def get(self, request, pk):
        course = tutor_course_or_404(request.user, pk)
        total_students = CourseRegistration.objects.filter(course=course).exclude(status='dropped').count()
        out = []
        for s in LiveSession.objects.filter(course=course).order_by('-starts_at')[:100]:
            att = s.attendances.all()
            verified = sum(1 for a in att if a.verified)
            out.append({
                'id': s.id, 'title': s.title, 'starts_at': s.starts_at, 'meet_url': s.meet_url,
                'notes': s.notes, 'recording_url': s.recording_url, 'has_notes_pdf': bool(s.notes_pdf),
                'archived': s.archived, 'hidden': s.hidden,
                'checked_in': len(list(att)), 'verified': verified,
                'attendance_pct': round(100 * verified / total_students) if total_students else 0,
            })
        return Response(out)

    def post(self, request, pk):
        course = tutor_course_or_404(request.user, pk)
        s = LiveSession.objects.create(
            course=course,
            title=request.data.get('title', ''),
            starts_at=request.data.get('starts_at'),
            meet_url=request.data.get('meet_url', ''),
            notes=request.data.get('notes', ''),
            recording_url=request.data.get('recording_url', ''),
            hidden=request.data.get('hidden', False),
        )
        return Response({'id': s.id, 'title': s.title, 'starts_at': s.starts_at})


class TutorSessionAttendance(APIView):
    permission_classes = [IsTutor]

    def get(self, request, pk):
        s = LiveSession.objects.select_related('course').filter(pk=pk, course__tutor_users=request.user).first()
        if not s:
            raise NotFound({'detail': 'Session not found.'})
        att = Attendance.objects.filter(session=s).select_related('user')
        return Response([{
            'id': a.id, 'name': f'{a.user.first_name} {a.user.last_name}'.strip() or a.user.email,
            'email': a.user.email, 'checked_in_at': a.checked_in_at,
            'verified': a.verified, 'verification_method': a.verification_method,
        } for a in att])


class TutorSubmissionList(APIView):
    permission_classes = [IsTutor]

    def get(self, request):
        qs = ProjectSubmission.objects.filter(course__tutor_users=request.user).select_related('user', 'course').order_by('-updated_at')
        if st := request.query_params.get('status'):
            qs = qs.filter(status=st)
        if cid := request.query_params.get('course'):
            qs = qs.filter(course_id=cid)
        return Response([{
            'id': p.id, 'name': f'{p.user.first_name} {p.user.last_name}'.strip() or p.user.email,
            'email': p.user.email, 'course': p.course.name, 'course_id': p.course.id,
            'link': p.link, 'notes': p.notes, 'status': p.status, 'feedback': p.feedback, 'updated_at': p.updated_at,
        } for p in qs[:500]])


class TutorSubmissionDetail(APIView):
    permission_classes = [IsTutor]

    def get_object(self, pk):
        p = ProjectSubmission.objects.select_related('user', 'course').filter(pk=pk, course__tutor_users=self.request.user).first()
        if not p:
            raise NotFound({'detail': 'Submission not found.'})
        return p

    def get(self, request, pk):
        p = self.get_object(pk)
        return Response({'id': p.id, 'name': f'{p.user.first_name} {p.user.last_name}'.strip() or p.user.email,
                         'email': p.user.email, 'course': p.course.name, 'link': p.link, 'notes': p.notes,
                         'status': p.status, 'feedback': p.feedback, 'updated_at': p.updated_at})

    def patch(self, request, pk):
        p = self.get_object(pk)
        if 'status' in request.data:
            if request.data['status'] not in dict(ProjectSubmission.Status.choices):
                raise ValidationError({'detail': 'Invalid status.'})
            p.status = request.data['status']
        if 'feedback' in request.data:
            p.feedback = str(request.data['feedback'])[:2000]
        p.save()
        return Response({'id': p.id, 'status': p.status, 'feedback': p.feedback})


class TutorQuizAttempts(APIView):
    permission_classes = [IsTutor]

    def get(self, request, pk):
        course = tutor_course_or_404(request.user, pk)
        return Response(QuizAttemptSer(QuizAttempt.objects.filter(course=course).select_related('user', 'course').order_by('-created_at')[:500], many=True).data)


class TutorProjectCreate(APIView):
    """Tutors can create project assignments for their courses."""
    permission_classes = [IsTutor]

    def post(self, request):
        course_id = request.data.get('course')
        if not course_id:
            raise ValidationError({'detail': 'course is required.'})
        course = tutor_course_or_404(request.user, course_id)
        p = Project.objects.create(
            course=course,
            title=request.data.get('title', ''),
            brief=request.data.get('brief', ''),
            requirements=request.data.get('requirements', []),
        )
        return Response({'id': p.id, 'title': p.title, 'course': p.course.name})


class TutorModuleList(APIView):
    """Tutors can list and create modules for their courses."""
    permission_classes = [IsTutor]

    def get(self, request, pk):
        course = tutor_course_or_404(request.user, pk)
        return Response([{
            'id': m.id, 'title': m.title, 'order': m.order,
            'lessons': [{'id': l.id, 'title': l.title, 'kind': l.kind, 'order': l.order} for l in m.lessons.all()],
        } for m in course.modules.all()])

    def post(self, request, pk):
        course = tutor_course_or_404(request.user, pk)
        m = Module.objects.create(
            course=course,
            title=str(request.data.get('title') or '').strip()[:150],
            order=int(request.data.get('order') or 0),
        )
        return Response({'id': m.id, 'title': m.title, 'order': m.order}, status=201)


class TutorModuleDetail(APIView):
    """Tutors can rename/reorder or delete a module."""
    permission_classes = [IsTutor]

    def _get(self, request, pk, module_pk):
        course = tutor_course_or_404(request.user, pk)
        return Module.objects.filter(pk=module_pk, course=course).first()

    def patch(self, request, pk, module_pk):
        m = self._get(request, pk, module_pk)
        if not m:
            raise NotFound({'detail': 'Module not found.'})
        if 'title' in request.data:
            m.title = str(request.data['title'])[:150].strip()
        if 'order' in request.data:
            m.order = int(request.data['order'] or 0)
        m.save()
        return Response({'id': m.id, 'title': m.title, 'order': m.order})

    def delete(self, request, pk, module_pk):
        m = self._get(request, pk, module_pk)
        if not m:
            raise NotFound({'detail': 'Module not found.'})
        m.delete()
        return Response(status=204)


class TutorQuizQuestionCreate(APIView):
    """Tutors can create quiz questions for their courses."""
    permission_classes = [IsTutor]

    def post(self, request):
        course_id = request.data.get('course')
        if not course_id:
            raise ValidationError({'detail': 'course is required.'})
        course = tutor_course_or_404(request.user, course_id)
        q = QuizQuestion.objects.create(
            course=course,
            text=str(request.data.get('text') or '').strip()[:300],
            options=request.data.get('options') or [],
            correct=int(request.data.get('correct') or 0),
            order=int(request.data.get('order') or 0),
        )
        return Response({'id': q.id, 'text': q.text, 'course': q.course.name}, status=201)


class TutorQuestionsList(APIView):
    permission_classes = [IsTutor]

    def get(self, request, pk):
        course = tutor_course_or_404(request.user, pk)
        return Response([{'id': q.id, 'text': q.text, 'options': q.options, 'correct': q.correct, 'order': q.order}
                         for q in course.questions.all()])

    def post(self, request, pk):
        course = tutor_course_or_404(request.user, pk)
        q = QuizQuestion.objects.create(
            course=course,
            text=str(request.data.get('text') or '').strip()[:300],
            options=request.data.get('options') or [],
            correct=int(request.data.get('correct') or 0),
            order=int(request.data.get('order') or 0),
        )
        return Response({'id': q.id, 'text': q.text}, status=201)


class TutorQuestionDetail(APIView):
    permission_classes = [IsTutor]

    def _get(self, request, pk, q_pk):
        course = tutor_course_or_404(request.user, pk)
        return QuizQuestion.objects.filter(pk=q_pk, course=course).first()

    def patch(self, request, pk, q_pk):
        q = self._get(request, pk, q_pk)
        if not q:
            raise NotFound({'detail': 'Question not found.'})
        for f in ('text', 'order'):
            if f in request.data:
                setattr(q, f, str(request.data[f])[:300] if f == 'text' else int(request.data[f] or 0))
        if 'options' in request.data:
            q.options = request.data['options'] or []
        if 'correct' in request.data:
            q.correct = int(request.data['correct'] or 0)
        q.save()
        return Response({'id': q.id, 'text': q.text})

    def delete(self, request, pk, q_pk):
        q = self._get(request, pk, q_pk)
        if not q:
            raise NotFound({'detail': 'Question not found.'})
        q.delete()
        return Response(status=204)


# ---------------------------------------------------------------- lesson Q&A, resources, announcements, quiz review
def can_discuss(user, course):
    """Registered students, the course tutor, and staff can read/post lesson comments."""
    return bool(user.is_authenticated and (user.is_staff or course.tutor_users.filter(id=user.id).exists() or registration_for(user, course)))


def comment_json(c):
    return {'id': c.id, 'body': c.body, 'is_tutor': c.is_tutor, 'parent': c.parent_id,
            'name': f'{c.user.first_name} {c.user.last_name}'.strip() or c.user.email.split('@')[0],
            'date': c.created_at}


class LessonComments(APIView):
    permission_classes = [IsAuthenticated]

    def get_lesson(self, pk):
        lesson = Lesson.objects.filter(pk=pk, module__course__is_published=True).select_related('module__course').first()
        if not lesson:
            raise NotFound('Lesson not found.')
        return lesson

    def get(self, request, pk):
        lesson = self.get_lesson(pk)
        course = lesson.module.course
        if not can_discuss(request.user, course):
            raise PermissionDenied({'detail': 'Register for this course to join the discussion.'})
        top = [c for c in lesson.comments.select_related('user').filter(parent__isnull=True)]
        replies = {}
        for r in lesson.comments.select_related('user').filter(parent__isnull=False):
            replies.setdefault(r.parent_id, []).append(comment_json(r))
        return Response([dict(comment_json(c), replies=replies.get(c.id, [])) for c in top])

    def post(self, request, pk):
        lesson = self.get_lesson(pk)
        course = lesson.module.course
        if not can_discuss(request.user, course):
            raise PermissionDenied({'detail': 'Register for this course to join the discussion.'})
        body = str(request.data.get('body') or '').strip()[:1000]
        if not body:
            raise ValidationError({'detail': 'Write a comment first.'})
        parent = None
        if pid := request.data.get('parent'):
            parent = lesson.comments.filter(pk=pid).first()
            if not parent:
                raise ValidationError({'detail': 'Parent comment not found.'})
        is_tutor = bool(request.user.is_staff or course.tutor_users.filter(id=request.user.id).exists())
        c = LessonComment.objects.create(lesson=lesson, user=request.user, parent=parent, body=body, is_tutor=is_tutor)
        return Response(comment_json(c), status=201)


class AdminResourceSer(serializers.ModelSerializer):
    has_pdf = serializers.SerializerMethodField()

    class Meta:
        model = LessonResource
        fields = ['id', 'lesson', 'title', 'url', 'pdf', 'pdf_name', 'order', 'has_pdf']
        read_only_fields = ['id', 'lesson', 'pdf_name', 'has_pdf']
        extra_kwargs = {'url': {'required': False, 'allow_blank': True, 'allow_null': True}}

    def get_has_pdf(self, obj):
        return bool(obj.pdf)


class AdminLessonResourceList(generics.ListCreateAPIView):
    permission_classes = [IsAdminUser]
    serializer_class = AdminResourceSer
    pagination_class = None

    def get_queryset(self):
        return LessonResource.objects.filter(lesson_id=self.kwargs['lesson_pk'])

    def perform_create(self, serializer):
        serializer.save(lesson_id=self.kwargs['lesson_pk'])


class AdminLessonResourceDetail(generics.RetrieveUpdateDestroyAPIView):
    permission_classes = [IsAdminUser]
    serializer_class = AdminResourceSer
    queryset = LessonResource.objects.all()


class LessonResourcePDFUpload(APIView):
    permission_classes = [IsAdminUser]
    MAX_BYTES = 3 * 1024 * 1024  # 3MB

    def post(self, request, pk):
        import base64
        resource = LessonResource.objects.filter(pk=pk).first()
        if not resource:
            raise NotFound('Resource not found.')
        name = str(request.data.get('name') or 'resource.pdf')[:200]
        raw = request.data.get('data') or ''
        try:
            blob = base64.b64decode(raw, validate=True)
        except Exception:
            raise ValidationError({'detail': 'Invalid file data.'})
        if len(blob) > self.MAX_BYTES:
            raise ValidationError({'detail': 'File too large — keep the PDF under 3MB.'})
        resource.pdf = blob
        resource.pdf_name = name
        resource.save(update_fields=['pdf', 'pdf_name'])
        return Response({'detail': 'PDF uploaded.', 'name': name})

    def delete(self, request, pk):
        resource = LessonResource.objects.filter(pk=pk).first()
        if not resource:
            raise NotFound('Resource not found.')
        resource.pdf = None
        resource.pdf_name = ''
        resource.save(update_fields=['pdf', 'pdf_name'])
        return Response({'detail': 'PDF removed.'})


class LessonResourcePDFDownload(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, pk):
        resource = LessonResource.objects.filter(pk=pk).first()
        if not resource or not resource.pdf:
            raise NotFound('No PDF for this resource.')
        lesson = resource.lesson
        course = lesson.module.course
        reg = registration_for(request.user, course)
        if not reg:
            raise PermissionDenied({'detail': 'You are not registered for this course.'})
        resp = HttpResponse(bytes(resource.pdf), content_type='application/pdf')
        fname = resource.pdf_name or f'resource-{resource.id}.pdf'
        resp['Content-Disposition'] = f'attachment; filename="{fname}"'
        return resp


class LessonBookmarkToggle(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, pk):
        lesson = Lesson.objects.filter(pk=pk, module__course__is_published=True).select_related('module__course').first()
        if not lesson:
            raise NotFound('Lesson not found.')
        course = lesson.module.course
        reg = registration_for(request.user, course)
        if not reg:
            raise PermissionDenied({'detail': 'You are not registered for this course.'})
        bookmark, created = LessonBookmark.objects.get_or_create(user=request.user, lesson=lesson)
        if not created:
            bookmark.delete()
            return Response({'bookmarked': False})
        return Response({'bookmarked': True})


class LessonBookmarkList(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        bookmarks = LessonBookmark.objects.filter(user=request.user).select_related('lesson__module__course')
        data = []
        for b in bookmarks:
            data.append({
                'id': b.id,
                'lesson_id': b.lesson.id,
                'lesson_title': b.lesson.title,
                'course_id': b.lesson.module.course.id,
                'course_name': b.lesson.module.course.name,
                'course_slug': b.lesson.module.course.slug,
                'created_at': b.created_at
            })
        return Response(data)


class AnnouncementSer(serializers.ModelSerializer):
    author_name = serializers.SerializerMethodField()

    class Meta:
        model = CourseAnnouncement
        fields = ['id', 'course', 'title', 'body', 'pinned', 'author_name', 'created_at']
        read_only_fields = ['id', 'author_name', 'created_at']

    def get_author_name(self, o):
        if not o.author:
            return 'Techive'
        return f'{o.author.first_name} {o.author.last_name}'.strip() or o.author.email.split('@')[0]


class CourseAnnouncements(APIView):
    """Students (registered) read announcements for a course."""
    permission_classes = [IsAuthenticated]

    def get(self, request, slug):
        course = course_by(slug)
        if not registration_for(request.user, course):
            raise PermissionDenied({'detail': 'Register for this course first.'})
        return Response(AnnouncementSer(course.announcements.select_related('author')[:20], many=True).data)


class AdminAnnouncementList(generics.ListCreateAPIView):
    permission_classes = [IsAdminUser]
    serializer_class = AnnouncementSer
    pagination_class = None

    def get_queryset(self):
        qs = CourseAnnouncement.objects.select_related('author', 'course').all()
        if cid := self.request.query_params.get('course'):
            qs = qs.filter(course_id=cid)
        return qs

    def perform_create(self, serializer):
        serializer.save(author=self.request.user)


class AdminAnnouncementDetail(generics.RetrieveUpdateDestroyAPIView):
    permission_classes = [IsAdminUser]
    serializer_class = AnnouncementSer
    queryset = CourseAnnouncement.objects.all()


class TutorAnnouncements(APIView):
    permission_classes = [IsTutor]

    def get(self, request, pk):
        course = tutor_course_or_404(request.user, pk)
        return Response(AnnouncementSer(course.announcements.select_related('author')[:20], many=True).data)

    def post(self, request, pk):
        course = tutor_course_or_404(request.user, pk)
        title = str(request.data.get('title') or '').strip()[:200]
        body = str(request.data.get('body') or '').strip()[:3000]
        if not title or not body:
            raise ValidationError({'detail': 'Title and message are required.'})
        a = CourseAnnouncement.objects.create(course=course, author=request.user, title=title, body=body,
                                              pinned=bool(request.data.get('pinned')))
        return Response(AnnouncementSer(a).data, status=201)


class TutorCourseComments(APIView):
    """Recent lesson comments across a tutor's course — powers the Q&A tab."""
    permission_classes = [IsTutor]

    def get(self, request, pk):
        course = tutor_course_or_404(request.user, pk)
        qs = (LessonComment.objects.filter(lesson__module__course=course)
              .select_related('user', 'lesson').order_by('-created_at')[:200])
        return Response([dict(comment_json(c), lesson_id=c.lesson_id, lesson_title=c.lesson.title) for c in qs])


class QuizReview(APIView):
    """A student reviews their own quiz attempt: each question, their answer, the correct one."""
    permission_classes = [IsAuthenticated]

    def get(self, request, pk):
        attempt = QuizAttempt.objects.filter(pk=pk, user=request.user).select_related('course').first()
        if not attempt:
            raise NotFound('Attempt not found.')
        questions = list(attempt.course.questions.all())
        out = []
        for q in questions:
            chosen = attempt.answers.get(str(q.id))
            try:
                chosen = int(chosen) if chosen is not None else None
            except (TypeError, ValueError):
                chosen = None
            out.append({'id': q.id, 'text': q.text, 'options': q.options, 'correct': q.correct,
                        'chosen': chosen, 'is_correct': chosen == q.correct})
        return Response({'score': attempt.score, 'passed': attempt.passed, 'pass_mark': attempt.course.quiz_pass_mark,
                         'created_at': attempt.created_at, 'questions': out})


# ---------------------------------------------------------------- certificates (manual upload + verification codes)
def generate_cert_code(course, year=None):
    """Generate code like TA-PY-2026-0001"""
    import datetime
    year = year or datetime.datetime.now().year
    prefix = f"TA-{course.slug[:2].upper()}-{year}-"
    # Get next sequence number
    existing = CertificateCode.objects.filter(code__startswith=prefix).count()
    seq = existing + 1
    return f"{prefix}{seq:04d}"


class CertificateTemplateUpload(APIView):
    permission_classes = [IsAdminUser]
    MAX_BYTES = 10 * 1024 * 1024  # 10MB

    def post(self, request):
        import base64
        course_id = request.data.get('course')
        course = Course.objects.filter(pk=course_id).first()
        if not course:
            raise ValidationError({'detail': 'Course not found.'})
        pdf_data = request.data.get('pdf_data') or ''
        png_data = request.data.get('png_data') or ''
        pdf_name = str(request.data.get('pdf_name') or 'certificate.pdf')[:200]
        try:
            pdf_blob = base64.b64decode(pdf_data, validate=True) if pdf_data else None
            png_blob = base64.b64decode(png_data, validate=True) if png_data else None
        except Exception:
            raise ValidationError({'detail': 'Invalid file data.'})
        if not pdf_blob:
            raise ValidationError({'detail': 'PDF file is required.'})
        if len(pdf_blob) > self.MAX_BYTES:
            raise ValidationError({'detail': 'File too large — keep under 10MB.'})
        # Deactivate old templates
        CertificateTemplate.objects.filter(course=course, is_active=True).update(is_active=False)
        template = CertificateTemplate.objects.create(
            course=course, pdf=pdf_blob, png=png_blob, pdf_name=pdf_name, is_active=True
        )
        return Response({'id': template.id, 'detail': 'Certificate template uploaded.'})


class CertificateTemplateList(APIView):
    permission_classes = [IsAdminUser]

    def get(self, request):
        templates = CertificateTemplate.objects.select_related('course')
        if cid := request.query_params.get('course'):
            templates = templates.filter(course_id=cid)
        return Response([{
            'id': t.id, 'course': t.course.id, 'course_name': t.course.name,
            'pdf_name': t.pdf_name, 'is_active': t.is_active, 'created_at': t.created_at
        } for t in templates])


class CertificateCodeGenerate(APIView):
    permission_classes = [IsAdminUser]

    def post(self, request):
        from django.contrib.auth import get_user_model
        User = get_user_model()
        user_id = request.data.get('user')
        course_id = request.data.get('course')
        user = User.objects.filter(pk=user_id).first()
        course = Course.objects.filter(pk=course_id).first()
        if not user or not course:
            raise ValidationError({'detail': 'User and course are required.'})
        # Check if code already exists for this user+course
        existing = CertificateCode.objects.filter(user=user, course=course).first()
        if existing:
            return Response({'code': existing.code, 'detail': 'Code already exists.'})
        code = generate_cert_code(course)
        template = CertificateTemplate.objects.filter(course=course, is_active=True).first()
        cert_code = CertificateCode.objects.create(user=user, course=course, code=code, template=template)
        return Response({'id': cert_code.id, 'code': code, 'verify_url': f'{settings.ACADEMY_URL}/verify/{code}'})


class CertificateCodeList(APIView):
    permission_classes = [IsAdminUser]

    def get(self, request):
        codes = CertificateCode.objects.select_related('user', 'course', 'template')
        if cid := request.query_params.get('course'):
            codes = codes.filter(course_id=cid)
        return Response([{
            'id': c.id, 'code': c.code, 'user_email': c.user.email, 'user_name': f'{c.user.first_name} {c.user.last_name}'.strip(),
            'course_name': c.course.name, 'downloaded': c.downloaded, 'emailed': c.emailed,
            'verify_url': f'{settings.ACADEMY_URL}/verify/{c.code}', 'created_at': c.created_at
        } for c in codes])


class CertificateVerify(APIView):
    """Public endpoint to verify a certificate code."""
    permission_classes = []

    def get(self, request, code):
        cert = CertificateCode.objects.filter(code=code.upper()).select_related('user', 'course', 'template').first()
        if not cert:
            return Response({'valid': False, 'detail': 'Certificate not found.'}, status=404)
        return Response({
            'valid': True,
            'code': cert.code,
            'student_name': f'{cert.user.first_name} {cert.user.last_name}'.strip() or cert.user.email,
            'course_name': cert.course.name,
            'issued_at': cert.created_at,
            'verify_url': f'{settings.ACADEMY_URL}/verify/{cert.code}'
        })


class CertificateDownload(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, code):
        cert = CertificateCode.objects.filter(code=code.upper(), user=request.user).select_related('course', 'template').first()
        if not cert:
            raise NotFound('Certificate not found.')
        if not cert.template or not cert.template.pdf:
            raise NotFound('Certificate template not available.')
        if cert.downloaded:
            return Response({'detail': 'Certificate already downloaded.'}, status=403)
        # Mark as downloaded
        cert.downloaded = True
        cert.downloaded_at = timezone.now()
        cert.save(update_fields=['downloaded', 'downloaded_at'])
        resp = HttpResponse(bytes(cert.template.pdf), content_type='application/pdf')
        fname = f'certificate-{cert.code}.pdf'
        resp['Content-Disposition'] = f'attachment; filename="{fname}"'
        return resp


class CertificateEmail(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, code):
        cert = CertificateCode.objects.filter(code=code.upper(), user=request.user).select_related('course', 'template').first()
        if not cert:
            raise NotFound('Certificate not found.')
        if cert.emailed:
            return Response({'detail': 'Certificate already emailed.'}, status=403)
        # Send email with certificate link
        verify_url = f'{settings.ACADEMY_URL}/verify/{cert.code}'
        download_url = f'{settings.API_URL}/api/academy/certificates/{cert.code}/download/'
        subject = f'Your Techive Academy Certificate - {cert.course.name}'
        message = f'''Dear {cert.user.first_name or cert.user.email},

Congratulations on completing {cert.course.name}!

Your certificate is ready. You can verify it at:
{verify_url}

Download your certificate:
{download_url}

Certificate Code: {cert.code}

Best regards,
Techive Academy Team'''
        try:
            send_mail(subject, message, settings.DEFAULT_FROM_EMAIL, [cert.user.email], fail_silently=False)
            cert.emailed = True
            cert.emailed_at = timezone.now()
            cert.save(update_fields=['emailed', 'emailed_at'])
            return Response({'detail': 'Certificate emailed successfully.'})
        except Exception as e:
            log.error(f'Failed to email certificate: {e}')
            return Response({'detail': 'Failed to send email. Please try again.'}, status=500)


class MyCertificateCodes(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        codes = CertificateCode.objects.filter(user=request.user).select_related('course')
        return Response([{
            'id': c.id, 'code': c.code, 'course_id': c.course.id, 'course_name': c.course.name,
            'downloaded': c.downloaded, 'emailed': c.emailed, 'verify_url': f'{settings.ACADEMY_URL}/verify/{c.code}',
            'created_at': c.created_at
        } for c in codes])


# ---------------------------------------------------------------- admin: tutor creation + student export
class AdminCreateTutor(APIView):
    permission_classes = [IsAdminUser]

    def post(self, request):
        from django.contrib.auth import get_user_model
        User = get_user_model()
        email = str(request.data.get('email') or '').strip().lower()
        name = str(request.data.get('name') or '').strip()
        password = str(request.data.get('password') or '')
        if not email or not password:
            raise ValidationError({'detail': 'Email and password are required.'})
        if User.objects.filter(email=email).exists():
            raise ValidationError({'detail': 'A user with this email already exists.'})
        user = User.objects.create_user(email=email, password=password, first_name=name.split()[0] if name else '', last_name=' '.join(name.split()[1:]) if name else '')
        # Send credentials email
        subject = 'Your Techive Academy Tutor Account'
        message = f'''Hi {name or email},

Your tutor account has been created for Techive Academy.

Login at: {settings.ACADEMY_URL}/tutor
Email: {email}
Password: {password}

Please change your password after first login.

Best regards,
Techive Academy Team'''
        try:
            send_mail(subject, message, settings.DEFAULT_FROM_EMAIL, [email], fail_silently=True)
        except Exception as e:
            log.error(f'Failed to send tutor credentials email: {e}')
        return Response({'id': user.id, 'email': user.email, 'detail': 'Tutor account created. Credentials sent to email.'})


class AdminStudentExport(APIView):
    permission_classes = [IsAdminUser]

    def get(self, request):
        from .csv_utils import stream_csv
        regs = CourseRegistration.objects.select_related('user', 'course').exclude(status='dropped')
        course_id = request.query_params.get('course')
        if course_id:
            regs = regs.filter(course_id=course_id)
        rows = [[r.user.email, f'{r.user.first_name} {r.user.last_name}'.strip(), r.user.phone, r.course.name, r.status, r.progress, r.payment_status, r.created_at.strftime('%Y-%m-%d')]
                for r in regs]
        return stream_csv('students.csv', ['email', 'name', 'phone', 'course', 'status', 'progress', 'payment_status', 'registered'], rows)


def _student_phones(course_id=None):
    regs = CourseRegistration.objects.select_related('user').exclude(status='dropped')
    if course_id:
        regs = regs.filter(course_id=course_id)
    phones = []
    for r in regs:
        p = sms.normalize_phone(r.user.phone)
        if p:
            phones.append(p)
    return sorted(set(phones))


class AdminSMSBlast(APIView):
    """Send a custom SMS to registered students (optionally filtered by course)."""
    permission_classes = [IsAdminUser]

    def post(self, request):
        message = (request.data.get('message') or '').strip()
        if not message:
            raise ValidationError({'message': 'Message is required.'})
        if len(message) > 918:  # ~6 SMS segments
            raise ValidationError({'message': 'Message is too long (max ~918 characters).'})
        if not sms.sms_configured():
            return Response({'detail': 'SMS is not configured yet. Add AT_API_KEY to the API environment.'}, status=503)
        course_id = request.data.get('course') or None
        phones = _student_phones(course_id)
        if not phones:
            return Response({'detail': 'No students with phone numbers found.', 'sent': 0}, status=400)
        sent, failed, err = sms.send_sms(phones, message)
        if err:
            return Response({'detail': err, 'sent': sent, 'failed': failed}, status=502)
        return Response({'sent': sent, 'failed': failed, 'total': len(phones)})


class AdminSMSPaymentReminders(APIView):
    """Remind students with unpaid/part-paid registrations to complete payment."""
    permission_classes = [IsAdminUser]

    def post(self, request):
        if not sms.sms_configured():
            return Response({'detail': 'SMS is not configured yet. Add AT_API_KEY to the API environment.'}, status=503)
        regs = (CourseRegistration.objects.select_related('user', 'course')
                .filter(payment_status__in=[CourseRegistration.Payment.UNPAID, CourseRegistration.Payment.PARTIAL],
                        course__is_published=True)
                .exclude(status='dropped'))
        course_id = request.data.get('course') or None
        if course_id:
            regs = regs.filter(course_id=course_id)
        by_course = {}
        for r in regs:
            p = sms.normalize_phone(r.user.phone)
            if p:
                by_course.setdefault(r.course.name, []).append(p)
        if not by_course:
            return Response({'detail': 'No unpaid students with phone numbers found.', 'sent': 0}, status=400)
        results = {}
        total_sent = 0
        errors = []
        for course_name, phones in by_course.items():
            msg = (f'Techive Academy: Your spot in {course_name} is reserved but payment is still pending. '
                   f'Complete payment to unlock all lessons: {settings.ACADEMY_URL}/dashboard — Techive IT Solutions')
            sent, failed, err = sms.send_sms(phones, msg)
            results[course_name] = {'sent': sent, 'failed': len(failed)}
            total_sent += sent
            if err:
                errors.append(f'{course_name}: {err}')
        return Response({'sent': total_sent, 'by_course': results, 'errors': errors})


class AdminTestEmail(APIView):
    """Send a test email to the admin's own address to verify email is configured."""
    permission_classes = [IsAdminUser]

    def post(self, request):
        subject = 'Techive Academy Email Test'
        message = f'''Hi {request.user.email},

This is a test email from Techive Academy to verify that email sending is working.

If you received this, your email configuration is correct.

Best regards,
Techive Academy Team'''
        try:
            send_mail(subject, message, settings.DEFAULT_FROM_EMAIL, [request.user.email], fail_silently=False)
            return Response({'detail': f'Test email sent to {request.user.email}'})
        except Exception as e:
            log.error(f'Email test failed: {e}')
            return Response({'detail': f'Email failed: {e}'}, status=502)



class SMSDeliveryCallback(APIView):
    """Africa's Talking delivery status callback."""
    permission_classes = []  # No auth required for callbacks

    def post(self, request):
        import logging
        log = logging.getLogger(__name__)
        log.info(f'SMS callback received: {request.data}')
        return Response({'status': 'ok'})


class MpesaCallback(APIView):
    """M-Pesa STK Push callback endpoint."""
    permission_classes = []  # No auth required for callbacks

    def post(self, request):
        import logging
        log = logging.getLogger(__name__)
        data = request.data
        log.info(f'M-Pesa callback received: {data}')
        try:
            callback_data = data.get('Body', {}).get('stkCallback', {})
            checkout_id = callback_data.get('CheckoutRequestID')
            merchant_id = callback_data.get('MerchantRequestID')
            result_code = callback_data.get('ResultCode')
            result_desc = callback_data.get('ResultDesc', '')
            callback_metadata = callback_data.get('CallbackMetadata', {}).get('Item', [])
            amount = None
            mpesa_receipt = None
            phone_number = None
            for item in callback_metadata:
                name = item.get('Name')
                value = item.get('Value')
                if name == 'Amount':
                    amount = value
                elif name == 'MpesaReceiptNumber':
                    mpesa_receipt = value
                elif name == 'PhoneNumber':
                    phone_number = value
            payment = Payment.objects.filter(mpesa_checkout_id=checkout_id).first()
            if not payment:
                payment = Payment.objects.filter(mpesa_checkout_id__icontains=merchant_id[:20]).first()
            if not payment:
                log.error(f'M-Pesa payment not found for checkout: {checkout_id}')
                return Response({'status': 'ok'})
            if result_code == 0 and amount:
                record_success(payment, 'mpesa')
                log.info(f'M-Pesa payment successful: {checkout_id} amount {amount} receipt {mpesa_receipt}')
            else:
                payment.status = Payment.Status.FAILED
                payment.save(update_fields=['status'])
                log.info(f'M-Pesa payment failed: {checkout_id} code {result_code} desc {result_desc}')
            return Response({'status': 'ok'})
        except Exception as e:
            log.error(f'M-Pesa callback error: {e}')
            return Response({'status': 'ok'})

