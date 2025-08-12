import datetime
import logging
import math

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import login, logout
from django.contrib.auth.decorators import login_required, user_passes_test
from django.contrib.auth.mixins import LoginRequiredMixin, UserPassesTestMixin
from django.contrib.auth.tokens import PasswordResetTokenGenerator
from django.contrib.auth.views import PasswordResetConfirmView, INTERNAL_RESET_SESSION_TOKEN
from django.contrib.sites.shortcuts import get_current_site
from django.core.cache import cache
from django.core.exceptions import PermissionDenied, ImproperlyConfigured
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Q
from django.http import HttpResponse, JsonResponse, HttpResponseRedirect
from django.shortcuts import render, get_object_or_404, redirect
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode
from django.views import View
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_POST

from accounts.forms import PartnerSignupForm, LoginForm, LoginAuthForm, ProfilePicForm, ProfileDetailsForm, \
    PartnerDocForm, WithdrawForm, PasswordResetForm, ClientSignupForm, ClientDocForm, LoanRequestForm
from accounts.models import User, Partner, PartnerDocument, WalletActivity, Client, ClientDocument, LoanRequest, PartnerLocation,DedicatedVehicleBooking,ClientRate
from accounts.tasks import loan_req_alert_admin_task
from accounts.utils import send_login_code, send_withdraw_code, new_wallet_activity, partner_summary, \
    client_orders_chart_data, client_summary
from elph2.utils import send_email
from orders.models import Order2, Invoice
from orders.utils import order_next_stop, partner_order_next_status_change
from utils.utils import pending_docs
from vehicles.models import Vehicle, VehicleType

account_types = {
    settings.PARTNERS_HOST: 'partner',
    settings.CLIENTS_HOST: 'client',
    settings.ADMINS_HOST: 'admin',
}

logger = logging.getLogger(__name__)

def is_partner_check(user):
    return Partner.objects.filter(user=user).exists()


def is_client_check(user):
    return Client.objects.filter(user=user).exists()


class SignupView(View):

    templates = {
        'partner': 'accounts/partner_signup.html',
        'client': 'accounts/client_signup.html',
    }

    def get_account_type(self, request):
        domain = get_current_site(request).domain
        # Handle www subdomain
        if domain.startswith('www.'):
            domain = domain[4:]
        return account_types.get(domain)

    def get(self, request):
        account_type = self.get_account_type(request)
        if not account_type or account_type not in self.templates:
            # Log the invalid domain access attempt
            logger.warning(f"Invalid domain access attempt: {get_current_site(request).domain}")
            return HttpResponse(status=404)

        return render(request, self.templates[account_type])

    def post(self, request):
        account_type = account_types.get(get_current_site(self.request).domain)

        if account_type == 'partner':
            # Partner
            form = PartnerSignupForm(data=self.request.POST)
        elif account_type == 'client':
            # Client
            form = ClientSignupForm(data=self.request.POST)
        else:
            return HttpResponse(status=404)

        if not form.is_valid():
            # Invalid data
            return JsonResponse(data={'errors': form.errors}, status=400)

        # Create account
        user = form.create_account()
        
        # Handle organization creation for clients
        if account_type == 'client' and hasattr(user, 'client'):
            # Check if this is the first client user (no existing organizations)
            from accounts.models import Organization
            
            # Create a new organization for the user
            org_name = user.full_name or f"{user.email}'s Organization"
            organization = Organization.objects.create(name=org_name)
            
            # Set user as organization admin
            user.organization = organization
            user.is_org_admin = True
            user.save()

        # Successful
        messages.success(self.request, 'Account created. Please login to continue.')
        return JsonResponse(data={'next_url': '/login/'}, status=200)


class LoginView(View):

    def get(self, request):
        account_type = account_types.get(get_current_site(self.request).domain)
        context = {
            'account_type': account_type,
        }
        return render(self.request, 'accounts/login.html', context)

    def post(self, request):
        now = timezone.now()
        form = LoginForm(data=self.request.POST)
        if not form.is_valid():
            # Invalid data
            return JsonResponse(data={'errors': form.errors}, status=400)

        user = form.cleaned_data['user']
        account_type = account_types.get(get_current_site(self.request).domain)
        auth_urls = {
            'partner': reverse('login_auth', urlconf='logistics.partners_urls', args=[user.id_2]),
            'client': reverse('login_auth', urlconf='logistics.clients_urls', args=[user.id_2]),
            'admin': reverse('login_auth', urlconf='custom_admin.urls', args=[user.id_2])
        }

        if settings.DEBUG:
            dash_urls = {
                'partner': reverse('dashboard', urlconf='logistics.partners_urls'),
                'client': reverse('dashboard', urlconf='logistics.clients_urls'),
                'admin': reverse('dashboard', urlconf='custom_admin.urls')
            }
            # In debug mode, skip verification and log in directly
            login(self.request, user, backend='django.contrib.auth.backends.ModelBackend')
            next_url = '/'
            if account_type and account_type in dash_urls:
                next_url = dash_urls[account_type]
            messages.success(self.request, 'Logged in successfully (Debug mode)')
            logger.info(f"User {user.email} logged in (Debug mode) to next_url: {next_url}")
            return JsonResponse(data={'next_url': next_url}, status=200)

        # Production mode - continue with verification
        last_code_send = cache.get(f"last_login_code_send_{user.pk}")
        if last_code_send and (now - last_code_send).total_seconds() < 60:
            # Too fast
            msg = 'Please wait for 1 minute before requesting another login code.'
            return JsonResponse({'message': msg}, status=400)

        # Send login code
        code_sent = send_login_code(user)
        if not code_sent:
            # An error has occurred
            return JsonResponse(data={'message': 'An error has occurred. Please try again.'}, status=500)

        messages.success(self.request, 'Login code sent to your email address.')
        next_url = '/'
        if account_type and account_type in auth_urls:
            next_url = auth_urls[account_type]
        return JsonResponse(data={'next_url': next_url}, status=200)


class LoginAuthView(View):

    def get(self, request, user_id):
        user = get_object_or_404(User, id_2=user_id)
        context = {
            'user': user,
            'account_type': account_types.get(get_current_site(self.request).domain),
        }
        return render(self.request, 'accounts/login_auth.html', context)

    def post(self, request, user_id):
        user = get_object_or_404(User, id_2=user_id)
        form = LoginAuthForm(data=self.request.POST, user=user)

        if not form.is_valid():
            # Invalid data
            return JsonResponse(data={'errors': form.errors}, status=400)

        # Delete otp
        otp = form.cleaned_data['otp']
        otp.delete()

        # Login user
        login(self.request, user, backend='django.contrib.auth.backends.ModelBackend')
        return JsonResponse(data={'next_url': '/dashboard/'}, status=200)


def logout_view(request):
    logout(request)
    return redirect('/')


class PasswordResetView(View):
    template_name = 'accounts/password_reset/password_reset.html'

    def get(self, request):
        return render(request, self.template_name)

    def post(self, request):
        form = PasswordResetForm(self.request.POST)

        if not form.is_valid():
            # Invalid data
            return JsonResponse(data={'errors': form.errors}, status=400)

        user = form.cleaned_data['user']
        current_site = get_current_site(self.request)
        password_reset_token = PasswordResetTokenGenerator()
        token = password_reset_token.make_token(user=user)
        uid = urlsafe_base64_encode(force_bytes(user.pk))
        scheme = 'https' if self.request.is_secure() else 'http'

        account_type = account_types.get(current_site.domain)
        urls = {
            'partner': reverse(
                'password_reset_confirm', urlconf='logistics.partners_urls', args=[uid, token]
            ),
            'client': reverse(
                'password_reset_confirm', urlconf='logistics.clients_urls', args=[uid, token]
            )
        }
        url_path = f'{scheme}://{current_site.domain}'
        if account_type and account_type in urls:
            url_path += urls[account_type]
        else:
            url_path += "/"
        subject = f'{settings.SITE_NAME} Password Reset'
        html_content = render_to_string('accounts/password_reset/password_reset_email_html.html', {
            'user': user,
            'url_path': url_path,
            'subject': subject,
        })

        sent = send_email({
            'from_address': settings.DEFAULT_FROM_EMAIL,
            'to_addresses': [user.email],
            'subject': subject,
            'html_body': html_content,
        })

        if sent:
            # Successful
            data = {
                'message': 'We have sent you an email with password reset link.',
            }
            return JsonResponse(data=data, status=200)
        else:
            # An error has occurred
            return JsonResponse(data={'message': 'An error has occurred. Please try again later.'}, status=500)


class CustomPasswordResetConfirmView(PasswordResetConfirmView):
    success_url = '/login/'

    @method_decorator(sensitive_post_parameters())
    @method_decorator(never_cache)
    def dispatch(self, *args, **kwargs):
        if "uidb64" not in kwargs or "token" not in kwargs:
            raise ImproperlyConfigured(
                "The URL path must contain 'uidb64' and 'token' parameters."
            )

        self.validlink = False
        self.user = self.get_user(kwargs["uidb64"])

        if self.user is not None:
            token = kwargs["token"]
            if token == self.reset_url_token:
                session_token = self.request.session.get(INTERNAL_RESET_SESSION_TOKEN)
                if self.token_generator.check_token(self.user, session_token):
                    # If the token is valid, display the password reset form.
                    self.validlink = True
                    return super().dispatch(*args, **kwargs)
            else:
                if self.token_generator.check_token(self.user, token):
                    # Store the token in the session and redirect to the
                    # password reset form at a URL without the token. That
                    # avoids the possibility of leaking the token in the
                    # HTTP Referer header.
                    self.request.session[INTERNAL_RESET_SESSION_TOKEN] = token
                    redirect_url = self.request.path.replace(
                        token, self.reset_url_token
                    )
                    redirect_url = '/'.join([
                        p for p in redirect_url.split('/') if p and p not in ['clients', 'partners']
                    ])
                    redirect_url = f'/{redirect_url}/'
                    return HttpResponseRedirect(redirect_url)

        # Display the "Password reset unsuccessful" page.
        return self.render_to_response(self.get_context_data())

    def form_valid(self, form):
        messages.success(self.request, 'Your password has been changed.')
        return super().form_valid(form)


@login_required(redirect_field_name="")
@user_passes_test(is_partner_check, redirect_field_name="")
def partner_dashboard_view(request):
    partner = request.user.partner

    order = Order2.objects.filter(
        Q(vehicle_owner=partner) | Q(driver=partner)
    ).filter(status='PROCESSING').distinct().order_by('created_at').first()
    if not order:
        order = Order2.objects.filter(
            Q(vehicle_owner=partner) | Q(driver=partner)
        ).distinct().order_by('-created_at').first()

    summary = partner_summary(partner)
    summary['partner_docs'] = PartnerDocument.objects.filter(partner=partner)
    summary['pending_docs'] = pending_docs(partner.get_type(), partner)
    summary['order'] = order

    if partner.get_type() == 'driver':
        summary['driver_req'] = Vehicle.objects.filter(driver=partner, driver_consented=False).first()

    if order:
        summary['order_next_stop'] = order_next_stop(order)
        summary['order_next_status_change'] = partner_order_next_status_change(order.status, partner.get_type())

    return render(request, 'accounts/partner_dashboard.html', summary)


class PartnerWalletView(View, LoginRequiredMixin, UserPassesTestMixin):

    def test_func(self):
        if not is_partner_check(self.request.user) or not hasattr(self.request.user, 'partner'):
            return False
        partner = getattr(self.request.user, 'partner', None)
        if not partner:
            return False
        return getattr(partner, 'get_type', lambda: '')() == 'vehicle_owner'

    redirect_field_name = ""

    def get(self, request):
        wallet_activities = WalletActivity.objects.filter(user=self.request.user)
        context = {
            'min_withdraw': settings.MIN_WITHDRAW_AMOUNT,
            'max_withdraw': settings.MAX_WITHDRAW_AMOUNT,
            'min_loan': settings.MIN_LOAN_AMOUNT,
            'max_loan': settings.MAX_LOAN_AMOUNT,
            'loan_fee': settings.LOAN_FEE,
        }

        filtr = self.request.GET.get('filter')
        if filtr:
            from_date = filtr.split('|')[0]
            if from_date:
                from_date = datetime.datetime.strptime(
                    from_date, '%Y-%m-%d %H:%M'
                ).replace(tzinfo=datetime.timezone.utc)
                wallet_activities = wallet_activities.filter(created_at__gte=from_date)
                context['from_date'] = from_date.strftime('%Y-%m-%d %H:%M')

            to_date = filtr.split('|')[1]
            if to_date:
                to_date = datetime.datetime.strptime(
                    to_date, '%Y-%m-%d %H:%M'
                ).replace(tzinfo=datetime.timezone.utc)
                wallet_activities = wallet_activities.filter(created_at__lte=to_date)
                context['to_date'] = to_date.strftime('%Y-%m-%d %H:%M')

        wallet_activities = wallet_activities.order_by('-created_at')
        paginator = Paginator(wallet_activities, 10)  # Show 20 per page.
        page_number = request.GET.get('page')
        context['wallet_activities'] = paginator.get_page(page_number)

        return render(self.request, 'accounts/partner_wallet.html', context)

    def post(self, request):
        now = timezone.now()
        intent = self.request.POST['intent']
        user = self.request.user

        if intent == 'get_withdraw_code':
            # Check last code send
            last_code_send = cache.get(f"last_withdraw_code_send_{user.pk}")
            if last_code_send and (now - last_code_send).total_seconds() < 60:
                # Too fast
                msg = 'Please wait for 1 minute before requesting another security code.'
                return JsonResponse({'message': msg}, status=400)

            # Send login code
            code_sent = send_withdraw_code(user)
            if not code_sent:
                # An error has occurred
                return JsonResponse(data={'message': 'An error has occurred. Please try again.'}, status=500)

            return JsonResponse(data={'message': 'Security code sent to your account email address.'}, status=200)

        elif intent == 'withdraw':
            form = WithdrawForm(data=self.request.POST, user=self.request.user)
            if not form.is_valid():
                # Invalid data
                return JsonResponse(data={'errors': form.errors}, status=400)

            # Delete otp
            otp = form.cleaned_data['security_code']
            otp.delete()

            # Deduct amount
            amount = form.cleaned_data['amount']
            withdrawal = new_wallet_activity(
                user_id=user.pk,
                amount=-amount,
                event={
                    'remarks': 'Wallet withdrawal',
                    'event_type': 'WALLET_WITHDRAWAL',
                    'status': 'PENDING',
                    'phone_number': form.cleaned_data['mpesa_number'],
                }
            )

            # Deduct fee
            new_wallet_activity(
                user_id=user.pk,
                amount=-settings.WITHDRAWAL_FEE,
                event={
                    'remarks': 'Withdrawal fee',
                    'event_type': 'WITHDRAWAL_FEE',
                    'withdrawal_id': withdrawal.pk
                }
            )

            messages.success(
                self.request,
                f'Your withdrawal request of Ksh. {amount} has been received for processing.'
            )
            return JsonResponse(data={'callback': 'reload'}, status=200)


@require_POST
@login_required(redirect_field_name="")
@user_passes_test(is_partner_check, redirect_field_name="")
def loan_request_view(request):
    form = LoanRequestForm(data=request.POST, user=request.user)
    if not form.is_valid():
        # Invalid data
        return JsonResponse({'errors': form.errors}, status=400)

    amount = form.cleaned_data['amount']
    fee = math.ceil((settings.LOAN_FEE * amount) / 100)
    net_amount = amount - fee

    # Create request
    req = LoanRequest.objects.create(
        user=request.user,
        amount=amount,
        event={
            'fee': fee,
            'net_amount': net_amount,
            'mpesa_number': form.cleaned_data['mpesa_number'],
            'status': 'PENDING',
        }
    )
    transaction.on_commit(lambda: loan_req_alert_admin_task(req.pk))

    data = {
        'callback': 'close_modal',
        'modal': 'loan-request-modal',
        'message': f'Your loan request of Ksh. {amount} has been received for processing.'
    }
    return JsonResponse(data=data, status=200)


class SettingsView(View, LoginRequiredMixin):

    redirect_field_name = ""

    templates = {
        'partner': 'accounts/partner_settings.html',
        'client': 'accounts/client_settings.html',
    }

    def get(self, request):
        account_type = account_types.get(get_current_site(self.request).domain)
        context = {}

        if is_partner_check(self.request.user) and hasattr(self.request.user, 'partner'):
            # Partner docs
            partner = getattr(self.request.user, 'partner', None)
            if partner:
                context['partner_docs'] = PartnerDocument.objects.filter(partner__user=self.request.user)
                context['pending_docs'] = pending_docs(partner.get_type(), partner)

        elif is_client_check(self.request.user) and hasattr(self.request.user, 'client'):
            # Client docs
            client = getattr(self.request.user, 'client', None)
            if client:
                context['client_docs'] = ClientDocument.objects.filter(client=client)
                context['pending_docs'] = pending_docs(client.get_type(), client)

        template_key = account_type if account_type in self.templates else 'partner'
        return render(self.request, self.templates[template_key], context)

    def post(self, request):
        form_class = self.request.POST['form']

        if form_class == 'partner_doc' and not is_partner_check(self.request.user):
            # Not partner
            raise PermissionDenied

        form_classes = {
            'profile_details': ProfileDetailsForm(
                data=self.request.POST
            ),
            'profile_pic': ProfilePicForm(
                data=self.request.POST, files=self.request.FILES
            ),
            'partner_doc': PartnerDocForm(
                data=self.request.POST, files=self.request.FILES, user=self.request.user
            ),
            'client_doc': ClientDocForm(
                data=self.request.POST, files=self.request.FILES, user=self.request.user
            )
        }

        form = form_classes[form_class]

        if not form.is_valid():
            # Invalid data
            return JsonResponse({'errors': form.errors}, status=400)

        # Save data
        form.save()

        data = {
            'callback': form_class
        }
        if form_class == 'profile_pic' and hasattr(self.request.user, 'get_pic'):
            try:
                data['pic'] = self.request.user.get_pic()
            except:
                data['pic'] = ''

        elif form_class in ['partner_doc', 'client_doc']:
            data['callback'] = 'reload'
            messages.success(self.request, 'Document uploaded.')

        return JsonResponse(data=data, status=200)


@login_required(redirect_field_name="")
@user_passes_test(is_client_check, redirect_field_name="")
def client_dashboard_view(request):
    if not hasattr(request.user, 'client'):
        return redirect('/')
    
    client = request.user.client
    organization = request.user.organization
    
    # If user is part of an organization, show all orders for the organization
    if organization:
        # Get the primary client for the organization
        primary_client = Client.objects.filter(user__organization=organization, is_primary=True).first()
        client_to_use = primary_client if primary_client else client
        
        order = Order2.objects.filter(client=client_to_use).filter(status='PENDING').order_by('created_at').first()
        orders = Order2.objects.filter(client=client_to_use).exclude(status='CANCELLED').order_by('-created_at')[:10]
        invoice = Invoice.objects.filter(client=client_to_use, is_paid=False).order_by('created_at').first()
    else:
        # Original behavior for users not in an organization
        order = Order2.objects.filter(client=client).filter(status='PENDING').order_by('created_at').first()
        orders = Order2.objects.filter(client=client).exclude(status='CANCELLED').order_by('-created_at')[:10]
        invoice = Invoice.objects.filter(client=client, is_paid=False).order_by('created_at').first()
    
    context = {
        'client_docs': ClientDocument.objects.filter(client=client_to_use if organization else client),
        'pending_docs': pending_docs(client_to_use.get_type() if organization else client.get_type(), 
                                    client_to_use if organization else client),
        'order': order,
        'invoice': invoice,
        'orders_chart_data': client_orders_chart_data(client=client_to_use if organization else client),
        'summary': client_summary(client_to_use if organization else client),
        'orders': orders,
        'vehicle_types': VehicleType.objects.values_list('code', 'name').order_by('name'),
        'is_org_admin': request.user.is_org_admin,
        'organization': organization,
    }
    return render(request, 'accounts/client_dashboard.html', context)


@require_POST
@login_required(redirect_field_name="")
@user_passes_test(is_partner_check, redirect_field_name="")
def update_partner_location(request):
    """
    Update partner location
    """
    if not hasattr(request.user, 'partner'):
        return JsonResponse({'status': 'error', 'message': 'Not a partner'}, status=403)
        
    partner = request.user.partner
    
    # Only track location for verified partners with vehicles
    if not (partner.verified_owner or partner.verified_driver):
        return JsonResponse({'status': 'error', 'message': 'Partner not verified'}, status=403)
    
    # Get location data from request
    latitude = request.POST.get('latitude')
    longitude = request.POST.get('longitude')
    
    # Log location update
    logger.info(f"Location update for partner {partner.user.email}: {latitude}, {longitude}")
    
    # Save location data
    PartnerLocation.objects.create(partner=partner, latitude=latitude, longitude=longitude)
    
    return JsonResponse({'status': 'success'})

class DedicatedVehiclesView(LoginRequiredMixin, View):
    """Client view for managing dedicated vehicle bookings"""
    redirect_field_name = ""
    
    def get(self, request):
        if not hasattr(request.user, 'client'):
            messages.error(request, 'You must be a client to access this page.')
            return redirect('client_dashboard')
            
        client = request.user.client
        organization = request.user.organization
        
        # If user is part of an organization, use the primary client
        if organization:
            primary_client = Client.objects.filter(user__organization=organization, is_primary=True).first()
            client_to_use = primary_client if primary_client else client
        else:
            client_to_use = client
        
        # Get available dedicated pricing models for this client
        available_pricing = ClientRate.objects.filter(
            client=client_to_use,
            model_type='dedicated'
        ).select_related('vehicle_type', 'dedicated_pricing')
        
        # Get existing bookings
        existing_bookings = DedicatedVehicleBooking.objects.filter(
            client=client_to_use
        ).select_related('vehicle_type', 'pricing_model').order_by('-created_at')
        
        # Get active bookings
        now = timezone.now()
        active_bookings = existing_bookings.filter(
            status='active',
            start_date__lte=now,
            end_date__gte=now
        )
        
        context = {
            'available_pricing': available_pricing,
            'existing_bookings': existing_bookings,
            'active_bookings': active_bookings,
            'client': client_to_use,
            'is_org_admin': request.user.is_org_admin,
            'organization': organization,
        }
        
        return render(request, 'accounts/dedicated_vehicles.html', context)
    
    def post(self, request):
        if not hasattr(request.user, 'client'):
            return JsonResponse({'error': 'Access denied'}, status=403)
            
        client = request.user.client
        organization = request.user.organization
        
        # If user is part of an organization, use the primary client
        if organization:
            primary_client = Client.objects.filter(user__organization=organization, is_primary=True).first()
            client_to_use = primary_client if primary_client else client
        else:
            client_to_use = client
        
        action = request.POST.get('action')
        
        if action == 'create_booking':
            pricing_model_id = request.POST.get('pricing_model_id')
            payment_option = request.POST.get('payment_option')  # 'now' or 'later'
            
            try:
                pricing_model = ClientRate.objects.get(
                    id=pricing_model_id, 
                    client=client_to_use, 
                    model_type='dedicated'
                )
                
                # Calculate dates based on billing period
                start_date = timezone.now()
                billing_period = pricing_model.dedicated_pricing.billing_period
                
                if billing_period == 'hourly':
                    end_date = start_date + datetime.timedelta(hours=1)
                elif billing_period == 'daily':
                    end_date = start_date + datetime.timedelta(days=1)
                elif billing_period == 'monthly':
                    end_date = start_date + datetime.timedelta(days=30)
                
                # Create booking
                booking = DedicatedVehicleBooking.objects.create(
                    client=client_to_use,
                    pricing_model=pricing_model,
                    vehicle_type=pricing_model.vehicle_type,
                    start_date=start_date,
                    end_date=end_date,
                    total_amount=pricing_model.dedicated_pricing.rate,
                    status='pending_payment' if payment_option == 'later' else 'active',
                    paid_amount=pricing_model.dedicated_pricing.rate if payment_option == 'now' else 0
                )
                
                if payment_option == 'now':
                    messages.success(request, f'Dedicated vehicle booking created and activated: {booking.id_2}')
                else:
                    messages.success(request, f'Dedicated vehicle booking created: {booking.id_2}. Payment is due.')
                
                return JsonResponse({'callback': 'reload'}, status=200)
                
            except ClientRate.DoesNotExist:
                return JsonResponse({'error': 'Invalid pricing model'}, status=400)
            except Exception as e:
                logger.error(f"Error creating booking: {e}")
                return JsonResponse({'error': 'Failed to create booking'}, status=500)
        
        elif action == 'cancel_booking':
            booking_id = request.POST.get('booking_id')
            
            try:
                booking = DedicatedVehicleBooking.objects.get(
                    id=booking_id, 
                    client=client_to_use
                )
                booking.status = 'cancelled'
                booking.save()
                
                messages.success(request, f'Booking {booking.id_2} cancelled.')
                return JsonResponse({'callback': 'reload'}, status=200)
                
            except DedicatedVehicleBooking.DoesNotExist:
                return JsonResponse({'error': 'Booking not found'}, status=404)
        
        return JsonResponse({'error': 'Invalid action'}, status=400)