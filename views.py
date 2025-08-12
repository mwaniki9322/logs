import datetime
import decimal
import json
import logging

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required, user_passes_test
from django.contrib.auth.mixins import LoginRequiredMixin, UserPassesTestMixin
from django.contrib.auth.models import Group
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db.models import Q
from django.http import HttpResponse, JsonResponse, HttpResponseRedirect
from django.shortcuts import render, get_object_or_404
from django.urls import reverse, resolve
from django.utils import timezone
from django.views import View
from django.db import models, transaction

from accounts.models import Client, ClientDocument, Partner, PartnerDocument, User, ClientRate, LoanRequest, \
    PartnerLocation, ZoneBasedPricing, DedicatedVehicleBooking, DedicatedVehicleAssignment

from accounts.tasks import loan_acted_email_task
from accounts.utils import new_wallet_activity, approve_loan
from custom_admin.forms import UpdateClientForm, UpdatePartnerForm, UpdateVehicleForm, VehicleTypeForm, UpdateUserForm, \
    ChangePasswordForm, OrderAssignVehicleForm, ClientRateForm, EditClientRateForm, DistanceBasedPricingForm, \
    ZoneBasedPricingForm, PointBasedPricingForm, DedicatedVehiclePricingForm

from custom_admin.utils import elphways_payments_summary, revenue_chart_data, deliveries_chart_data, \
    top_vehicles_chart_data, distance_chart_data, loans_summary
from elph2.models import Payment as ElphwaysPayment
from elph2.utils import process_safaricom_payment as process_elphways_payment_task
from orders.forms import MultipleFileField
from orders.models import Order2, ORDER_CHOICES, Invoice, OrderDropOff, OrderQuote
from orders.utils_quotes import send_quote_response_email
from utils.utils import pending_docs, validate_file_size, jpeg_uploaded_img
from vehicles.models import Vehicle, VehicleType, VehicleDocument, DriverRemoval
from vehicles.utils import vehicle_revenue_chart_data, ROUTE_TRAVEL_MODES
from django import forms


def admin_test(user):
    return user.is_staff


# Create admin_required decorator that uses admin_test
def admin_required(view_func):
    return user_passes_test(admin_test, redirect_field_name="")(view_func)


logger = logging.getLogger(__name__)


@login_required(redirect_field_name="")
@user_passes_test(admin_test, redirect_field_name="")
def dashboard_view(request):
    now = timezone.now()
    pending_invoices = Order2.objects.filter(
        invoice__is_paid=False
    ).distinct().aggregate(models.Sum('price'))['price__sum']
    order = Order2.objects.filter(status='PROCESSING').order_by('created_at').first()
    if not order:
        order = Order2.objects.exclude(status='CANCELLED').order_by('-created_at').first()

    # Get pending quotes count
    from orders.models import OrderQuote
    pending_quotes_count = OrderQuote.objects.filter(status='PENDING').count()

    this_month_orders = Order2.objects.exclude(status='CANCELLED').filter(
        created_at__year=now.year,
        created_at__month=now.month
    ).count()
    today_orders = Order2.objects.exclude(status='CANCELLED').filter(
        created_at__year=now.year,
        created_at__month=now.month,
        created_at__day=now.day
    ).count()

    total_revenue = Order2.objects.exclude(status='CANCELLED').aggregate(models.Sum('price'))['price__sum'] or 0
    total_partner_pay = Order2.objects.exclude(status='CANCELLED').aggregate(models.Sum('partner_pay'))['partner_pay__sum'] or 0

    total_profit = total_revenue - total_partner_pay

    context = {
        'total_orders': Order2.objects.exclude(status='CANCELLED').count(),
        'total_clients': Client.objects.count(),
        'waiting_orders': Order2.objects.filter(status='PROCESSING').count(),
        'pending_invoices': pending_invoices if pending_invoices else decimal.Decimal('0.00'),
        'order': order,
        'revenue_chart_data': revenue_chart_data(),
        'deliveries_chart_data': deliveries_chart_data(),
        'top_vehicles_chart_data': top_vehicles_chart_data(),
        'distance_chart_data': distance_chart_data(),
        'total_vehicles': Vehicle.objects.count(),
        'moving_vehicles': Order2.objects.filter(status='IN_TRANSIT').count(),
        'complete_orders': Order2.objects.filter(status='COMPLETED').count(),
        'in_transit_orders': Order2.objects.filter(status='IN_TRANSIT').count(),
        'this_month_orders': this_month_orders,
        'today_orders': today_orders,
        'pending_quotes_count': pending_quotes_count,
        'total_revenue': total_revenue,
        'total_partner_pay': total_partner_pay,  # Your partner payment calculation
        'total_profit': total_profit  # Your profit calculation

    }
    return render(request, 'custom_admin/dashboard.html', context)


class PaymentsView(LoginRequiredMixin, UserPassesTestMixin, View):

    def test_func(self):
        return admin_test(self.request.user)

    def get(self, request, _type):
        if _type not in ['C2B', 'B2C']:
            return HttpResponse(status=404)

        query = self.request.GET.get('q')
        _filter = self.request.GET.get('filter')
        context = {
            'summary': elphways_payments_summary(_type),
            'status_filter': '',
            'from_date_filter': '',
            'to_date_filter': '',
            'transactions': None,
        }

        trans_q = ElphwaysPayment.objects.filter(
            event__payment_type=_type, trans_data__query_data__ResultCode='0'
        )
        if _filter:
            status = _filter.split('|')[0]
            if status:
                context['status_filter'] = status

                if status == 'PROCESSED':
                    trans_q = trans_q.filter(is_processed=True)

                elif status == 'NOT_PROCESSED':
                    trans_q = trans_q.filter(is_processed=False)

            from_date = _filter.split('|')[1]
            if from_date:
                from_date = datetime.datetime.strptime(
                    from_date, '%Y-%m-%d %H:%M'
                ).replace(tzinfo=datetime.timezone.utc)
                trans_q = trans_q.filter(created_at__gte=from_date)
                context['from_date_filter'] = from_date.strftime('%Y-%m-%d %H:%M')

            to_date = _filter.split('|')[2]
            if to_date:
                to_date = datetime.datetime.strptime(
                    to_date, '%Y-%m-%d %H:%M'
                ).replace(tzinfo=datetime.timezone.utc)
                trans_q = trans_q.filter(created_at__lte=to_date)
                context['to_date_filter'] = to_date.strftime('%Y-%m-%d %H:%M')

        if query:
            lookups = Q(
                trans_data__callback_data__Body__stkCallback__CallbackMetadata__Item__1__Value__icontains=query) | \
                      Q(trans_data__callback_data__Body__stkCallback__CallbackMetadata__Item__4__Value__icontains=query) | \
                      Q(trans_data__processor_data__acc_num__icontains=query)
            trans_q = trans_q.filter(lookups).distinct().order_by('-created_at')
        else:
            trans_q = trans_q.order_by('-created_at')

        paginator = Paginator(trans_q, 20)  # Show 20 per page.
        page_number = request.GET.get('page')
        trans = paginator.get_page(page_number)
        context['transactions'] = trans

        templates = {
            'C2B': 'custom_admin/elphways_c2b_payments.html',
            'B2C': 'custom_admin/elphways_b2c_payments.html',
        }
        return render(self.request, templates[_type], context)

    def post(self, request, _type):
        intent = self.request.POST['intent']
        if intent == 'process':
            # Process payment
            payment = get_object_or_404(ElphwaysPayment, pk=self.request.POST['payment'])
            if payment.is_processed:
                # Already processed
                return JsonResponse(data={"message": 'Transaction already processed.'}, status=400)

            # Process in the background
            process_elphways_payment_task(payment.pk)
            return JsonResponse(data={'message': 'The system will try processing the transaction.'}, status=200)


@login_required(redirect_field_name="")
@user_passes_test(admin_test, redirect_field_name="")
def clients_view(request):
    clients_q = Client.objects.all()
    query = request.GET.get('q')
    _filter = request.GET.get('filter')
    context = {}

    if _filter:
        if _filter not in ['company', 'individual']:
            return HttpResponse(status=404)

        clients_q = clients_q.filter(_type=_filter)
        context['c_type'] = _filter

    if query:
        lookups = Q(user__full_name__icontains=query) | Q(user__email__icontains=query) | \
                  Q(user__phone_number__icontains=query)
        clients_q = clients_q.filter(lookups).distinct().order_by('-user__date_joined')
    else:
        clients_q = clients_q.order_by('-user__date_joined')

    paginator = Paginator(clients_q, 20)  # Show 20 per page.
    page_number = request.GET.get('page')
    context['clients'] = paginator.get_page(page_number)

    return render(request, 'custom_admin/clients.html', context)


class ClientView(LoginRequiredMixin, UserPassesTestMixin, View):

    def test_func(self):
        return admin_test(self.request.user)

    def get(self, request, pk):
        client = get_object_or_404(Client, pk=pk)

       # Get pricing models with related specific pricing info
        pricing_models = ClientRate.objects.filter(client=client).select_related(
            'distance_pricing', 'zone_pricing', 'point_pricing', 'dedicated_pricing'
        )
        
        # Get dedicated vehicle bookings
        dedicated_bookings = DedicatedVehicleBooking.objects.filter(client=client).order_by('-created_at')
        
        context = {
            'client': client,
            'pending_docs': pending_docs(client.get_type(), client),
            'uploaded_docs': ClientDocument.objects.filter(client=client),
            'has_unverified_docs': ClientDocument.objects.filter(client=client, is_verified=False).exists(),
            'pricing_models': pricing_models,
            'vehicle_types': VehicleType.objects.order_by('name'),
            'dedicated_bookings': dedicated_bookings,
        }
        return render(self.request, 'custom_admin/single_client.html', context)

    def post(self, request, pk):
        client = get_object_or_404(Client, pk=pk)
        intent = self.request.POST['intent']

        if intent == 'accept_docs':
            ClientDocument.objects.filter(client=client).update(
                is_verified=True
            )
            messages.success(self.request, 'Documents verified.')
            return JsonResponse(data={"callback": 'reload'}, status=200)

        elif intent == 'delete_docs':
            ClientDocument.objects.filter(client=client).delete()
            messages.success(self.request, 'Documents deleted.')
            return JsonResponse(data={"callback": 'reload'}, status=200)

        elif intent == 'update':
            form = UpdateClientForm(data=self.request.POST, instance=client)
            if not form.is_valid():
                # Invalid data
                return JsonResponse({'errors': form.errors}, status=400)

            # Save
            form.save()
            messages.success(self.request, 'Changes saved.')
            return JsonResponse(data={"callback": 'reload'}, status=200)

        elif intent == 'set_rate':
            model_type = self.request.POST.get('model_type')

            if model_type == 'distance':
                form = DistanceBasedPricingForm(data=self.request.POST, client=client)
            elif model_type == 'zone':
                form = ZoneBasedPricingForm(data=self.request.POST, client=client)
            elif model_type == 'point-based':
                form = PointBasedPricingForm(data=self.request.POST, client=client)
            elif model_type == 'dedicated':
                form = DedicatedVehiclePricingForm(data=self.request.POST, client=client)

            else:
                return JsonResponse({'errors': {'model_type': ['Invalid pricing model type.']}}, status=400)

            if not form.is_valid():
                # Invalid data
                return JsonResponse({'errors': form.errors}, status=400)

            form.save()

            messages.success(self.request, 'Client pricing model saved.')
            return JsonResponse(data={"callback": 'reload'}, status=200)

        elif intent == 'edit_rate':
            pricing_model = get_object_or_404(ClientRate, client=client, pk=self.request.POST['id'])
            form = EditClientRateForm(data=self.request.POST, instance=pricing_model)

            if not form.is_valid():
                # Invalid data
                return JsonResponse({'errors': form.errors}, status=400)

            form.save()
            messages.success(self.request, 'Client pricing model updated.')
            return JsonResponse(data={"callback": 'reload'}, status=200)

        elif intent == 'delete_rate':
            ClientRate.objects.filter(client=client, pk=self.request.POST['id']).delete()
            messages.success(self.request, 'Client pricing model deleted.')
            return JsonResponse(data={"callback": 'reload'}, status=200)
        
        elif intent == 'create_dedicated_booking':
            from datetime import timedelta
            from django.utils import timezone
            
            pricing_model = get_object_or_404(ClientRate, client=client, pk=self.request.POST['pricing_model_id'])
            
            if pricing_model.model_type != 'dedicated':
                return JsonResponse({'message': 'Invalid pricing model for dedicated booking.'}, status=400)
            
            # Get booking details from form
            start_date = timezone.now()
            billing_period = pricing_model.dedicated_pricing.billing_period
            
            # Calculate end date based on billing period
            if billing_period == 'monthly':
                end_date = start_date + timedelta(days=30)
            elif billing_period == 'daily':
                end_date = start_date + timedelta(days=1)
            elif billing_period == 'hourly':
                end_date = start_date + timedelta(hours=1)
            
            # Create booking
            booking = DedicatedVehicleBooking.objects.create(
                client=client,
                pricing_model=pricing_model,
                vehicle_type=pricing_model.vehicle_type,
                start_date=start_date,
                end_date=end_date,
                total_amount=pricing_model.dedicated_pricing.rate,
                status='pending_payment'
            )
            
            messages.success(self.request, f'Dedicated vehicle booking created: {booking.id_2}')
            return JsonResponse(data={"callback": 'reload'}, status=200)
            
        elif intent == 'activate_booking':
            booking = get_object_or_404(DedicatedVehicleBooking, client=client, pk=self.request.POST['booking_id'])
            booking.status = 'active'
            booking.paid_amount = booking.total_amount
            booking.save()
            
            messages.success(self.request, f'Booking {booking.id_2} activated.')
            return JsonResponse(data={"callback": 'reload'}, status=200)
            
        elif intent == 'cancel_booking':
            booking = get_object_or_404(DedicatedVehicleBooking, client=client, pk=self.request.POST['booking_id'])
            booking.status = 'cancelled'
            booking.save()
            
            messages.success(self.request, f'Booking {booking.id_2} cancelled.')
            return JsonResponse(data={"callback": 'reload'}, status=200)
        else:
            raise PermissionDenied


class PricingZonesAPIView(LoginRequiredMixin, UserPassesTestMixin, View):
    def test_func(self):
        return admin_test(self.request.user)

    def get(self, request, pk):
        try:
            pricing_model = ClientRate.objects.get(pk=pk)

            if pricing_model.model_type != 'zone':
                return JsonResponse({'error': 'Not a zone-based pricing model'}, status=400)

            zone_pricing = ZoneBasedPricing.objects.get(pricing_model=pricing_model)

            return JsonResponse({
                'pricing_id': pricing_model.id,
                'zones': zone_pricing.zones
            })

        except (ClientRate.DoesNotExist, ZoneBasedPricing.DoesNotExist):
            return JsonResponse({'error': 'Pricing model not found'}, status=404)


@login_required(redirect_field_name="")
@user_passes_test(admin_test, redirect_field_name="")
def partners_view(request):
    partners_q = Partner.objects.all()
    query = request.GET.get('q')
    _filter = request.GET.get('filter')
    context = {}

    if _filter:
        if _filter not in ['vehicle_owner', 'driver']:
            return HttpResponse(status=404)

        partners_q = partners_q.filter(_type=_filter)
        context['p_type'] = _filter

    if query:
        lookups = Q(user__full_name__icontains=query) | Q(user__email__icontains=query) | \
                  Q(user__phone_number__icontains=query)
        partners_q = partners_q.filter(lookups).distinct().order_by('-user__date_joined')
    else:
        partners_q = partners_q.order_by('-user__date_joined')

    paginator = Paginator(partners_q, 20)  # Show 20 per page.
    page_number = request.GET.get('page')
    context['partners'] = paginator.get_page(page_number)

    return render(request, 'custom_admin/partners.html', context)


class PartnerView(LoginRequiredMixin, UserPassesTestMixin, View):

    def test_func(self):
        return admin_test(self.request.user)

    def get(self, request, pk):
        partner = get_object_or_404(Partner, pk=pk)
        context = {
            'partner': partner,
            'pending_docs': pending_docs(partner.get_type(), partner),
            'uploaded_docs': PartnerDocument.objects.filter(partner=partner),
            'has_unverified_docs': PartnerDocument.objects.filter(partner=partner, is_verified=False).exists(),
        }
        return render(self.request, 'custom_admin/single_partner.html', context)

    def post(self, request, pk):
        partner = get_object_or_404(Partner, pk=pk)
        intent = self.request.POST['intent']

        if intent == 'accept_docs':
            PartnerDocument.objects.filter(partner=partner).update(
                is_verified=True
            )
            messages.success(self.request, 'Documents verified.')
            return JsonResponse(data={"callback": 'reload'}, status=200)

        elif intent == 'delete_docs':
            PartnerDocument.objects.filter(partner=partner).delete()
            messages.success(self.request, 'Documents deleted.')
            return JsonResponse(data={"callback": 'reload'}, status=200)

        elif intent == 'update':
            form = UpdatePartnerForm(data=self.request.POST, instance=partner)
            if not form.is_valid():
                # Invalid data
                return JsonResponse({'errors': form.errors}, status=400)

            # Save
            form.save()
            messages.success(self.request, 'Changes saved.')
            return JsonResponse(data={"callback": 'reload'}, status=200)

        else:
            raise PermissionDenied


@login_required(redirect_field_name=None)
@user_passes_test(admin_test, redirect_field_name=None)
def vehicles_view(request, partner_id=None):
    context = {
        'vehicle_types': VehicleType.objects.values_list('code', 'name').order_by('name'),
    }
    if partner_id:
        partner = get_object_or_404(Partner, pk=partner_id)
        vehicles_q = Vehicle.objects.filter(Q(owner=partner) | Q(driver=partner))
        context['partner'] = partner
    else:
        vehicles_q = Vehicle.objects.all()

    query = request.GET.get('q')
    _filter = request.GET.get('filter')

    if _filter:
        if _filter not in VehicleType.objects.values_list('code', flat=True):
            return HttpResponse(status=404)

        vehicles_q = vehicles_q.filter(_type__code=_filter)
        context['v_type'] = _filter

    if query:
        lookups = Q(reg_no__icontains=query)
        vehicles_q = vehicles_q.filter(lookups).distinct().order_by('-id')
    else:
        vehicles_q = vehicles_q.distinct().order_by('-id')

    paginator = Paginator(vehicles_q, 20)  # Show 20 per page.
    page_number = request.GET.get('page')
    context['vehicles'] = paginator.get_page(page_number)

    return render(request, 'custom_admin/vehicles.html', context)


class VehicleView(LoginRequiredMixin, UserPassesTestMixin, View):

    def test_func(self):
        return admin_test(self.request.user)

    def get(self, request, pk):
        vehicle = get_object_or_404(Vehicle, pk=pk)
        context = {
            'vehicle': vehicle,
            'pending_docs': pending_docs('vehicle', vehicle),
            'uploaded_docs': VehicleDocument.objects.filter(vehicle=vehicle),
            'revenue_chart_data': vehicle_revenue_chart_data(vehicle),
            'has_unverified_docs': VehicleDocument.objects.filter(vehicle=vehicle, is_verified=False).exists(),
        }
        return render(self.request, 'custom_admin/single_vehicle.html', context)

    def post(self, request, pk):
        vehicle = get_object_or_404(Vehicle, pk=pk)
        intent = self.request.POST['intent']

        if intent == 'accept_docs':
            VehicleDocument.objects.filter(vehicle=vehicle).update(
                is_verified=True
            )
            messages.success(self.request, 'Documents verified.')
            return JsonResponse(data={"callback": 'reload'}, status=200)

        elif intent == 'delete_docs':
            VehicleDocument.objects.filter(vehicle=vehicle).delete()
            messages.success(self.request, 'Documents deleted.')
            return JsonResponse(data={"callback": 'reload'}, status=200)

        elif intent == 'update':
            form = UpdateVehicleForm(data=self.request.POST, instance=vehicle)
            if not form.is_valid():
                # Invalid data
                return JsonResponse({'errors': form.errors}, status=400)

            # Save
            form.save()
            messages.success(self.request, 'Changes saved.')
            return JsonResponse(data={"callback": 'reload'}, status=200)

        else:
            raise PermissionDenied


class VehicleTypesView(LoginRequiredMixin, UserPassesTestMixin, View):

    def test_func(self):
        return admin_test(self.request.user)

    def get(self, request):
        types_q = VehicleType.objects.order_by('name')
        paginator = Paginator(types_q, 10)  # Show 10 per page.
        page_number = request.GET.get('page')

        context = {
            'vehicle_types': paginator.get_page(page_number),
            'travel_modes': [(i[0], i[1]) for i in ROUTE_TRAVEL_MODES]
        }
        return render(self.request, 'custom_admin/vehicle_types.html', context)

    def post(self, request):
        intent = self.request.POST['intent']

        if intent == 'delete_type':
            VehicleType.objects.filter(pk=self.request.POST['id']).delete()
            messages.success(self.request, 'Vehicle type deleted.')
            return JsonResponse(data={"callback": 'reload'}, status=200)

        elif intent == 'edit_type':
            vehicle_type = get_object_or_404(VehicleType, pk=self.request.POST['id'])
            form = VehicleTypeForm(data=self.request.POST, files=self.request.FILES, instance=vehicle_type)
            if not form.is_valid():
                # Invalid data
                return JsonResponse({'errors': form.errors}, status=400)

            # Save
            form.save()
            messages.success(self.request, 'Vehicle type updated.')
            return JsonResponse(data={"callback": 'reload'}, status=200)

        elif intent == 'add_type':
            form = VehicleTypeForm(data=self.request.POST, files=self.request.FILES)
            if not form.is_valid():
                # Invalid data
                return JsonResponse({'errors': form.errors}, status=400)

            # Save
            form.save()
            messages.success(self.request, 'Vehicle type added.')
            return JsonResponse(data={"callback": 'reload'}, status=200)

        else:
            raise PermissionDenied


class DriverRemovalsView(LoginRequiredMixin, UserPassesTestMixin, View):

    def test_func(self):
        return admin_test(self.request.user)

    def get(self, request):
        removals = DriverRemoval.objects.order_by('created_at')
        paginator = Paginator(removals, 20)  # Show 20 per page.
        page_number = request.GET.get('page')
        context = {
            'removals': paginator.get_page(page_number)
        }
        return render(self.request, 'custom_admin/driver_removals.html', context)

    def post(self, request):
        intent = self.request.POST['intent']
        req = get_object_or_404(DriverRemoval, pk=self.request.POST['id'])
        if intent == 'cancel':
            req.delete()
            messages.success(self.request, 'Driver removal cancelled.')
            return JsonResponse(data={'callback': 'reload'}, status=200)

        elif intent == 'remove':
            vehicle = req.vehicle
            vehicle.driver = None
            vehicle.driver_consented = False
            vehicle.save()
            req.delete()
            messages.success(self.request, 'Driver removed from vehicle.')
            return JsonResponse(data={'callback': 'reload'}, status=200)

        else:
            raise PermissionDenied


@login_required(redirect_field_name="")
@user_passes_test(admin_test, redirect_field_name="")
def users_view(request):
    users_q = User.objects.all()
    query = request.GET.get('q')
    _filter = request.GET.get('filter')
    context = {}

    if query:
        lookups = Q(full_name__icontains=query) | Q(email__icontains=query) | \
                  Q(phone_number__icontains=query)
        users_q = users_q.filter(lookups).distinct().order_by('-date_joined')
    else:
        users_q = users_q.order_by('-date_joined')

    paginator = Paginator(users_q, 20)  # Show 20 per page.
    page_number = request.GET.get('page')
    context['users'] = paginator.get_page(page_number)

    return render(request, 'custom_admin/users.html', context)


class UserView(LoginRequiredMixin, UserPassesTestMixin, View):

    def test_func(self):
        return admin_test(self.request.user)

    def get(self, request, pk):
        user = get_object_or_404(User, pk=pk)
        assigned_groups = user.groups.order_by('name')
        unassigned_groups = Group.objects.exclude(
            id__in=assigned_groups.values_list('pk', flat=True)
        ).order_by('name')
        context = {
            'usr': user,
            'assigned_groups': assigned_groups,
            'unassigned_groups': unassigned_groups,
        }
        return render(self.request, 'custom_admin/single_user.html', context)

    def post(self, request, pk):
        user = get_object_or_404(User, pk=pk)
        intent = self.request.POST['intent']

        if intent == 'assign_group':
            group = get_object_or_404(Group, pk=self.request.POST['group'])
            user.groups.add(group)
            messages.success(self.request, 'User assigned to group.')
            return JsonResponse(data={"callback": 'reload'}, status=200)

        elif intent == 'remove_group':
            group = get_object_or_404(Group, pk=self.request.POST['group'])
            user.groups.remove(group)
            messages.success(self.request, 'User removed from group.')
            return JsonResponse(data={"callback": 'reload'}, status=200)

        elif intent == 'update':
            form = UpdateUserForm(data=self.request.POST, instance=user)
            if not form.is_valid():
                # Invalid data
                return JsonResponse({'errors': form.errors}, status=400)

            # Save
            form.save()
            messages.success(self.request, 'User details update.')
            return JsonResponse(data={"callback": 'reload'}, status=200)

        elif intent == 'change_password':
            form = ChangePasswordForm(data=request.POST)
            if not form.is_valid():
                # Invalid data
                return JsonResponse({'errors': form.errors}, status=400)

            user.set_password(form.cleaned_data['new_password1'])
            user.save()
            msg = 'Password changed successfully.'
            return JsonResponse(data={'callback': 'form_reset', 'message': msg}, status=200)

        elif intent == 'delete':
            user.delete()
            next_url = reverse('users', 'custom_admin.urls')
            messages.success(self.request, 'User delete successfully.')
            return JsonResponse(data={'next_url': next_url}, status=200)

        else:
            raise PermissionDenied


@login_required(redirect_field_name="")
@user_passes_test(admin_test, redirect_field_name="")
def orders_view(request, vehicle_id=None, partner_id=None, client_id=None, invoice_id=None):
    context = {
        'status_choices': ORDER_CHOICES,
        'path': reverse('orders', 'custom_admin.urls')
    }
    orders_q = Order2.objects.all()
    if vehicle_id:
        vehicle = get_object_or_404(Vehicle, pk=vehicle_id)
        orders_q = orders_q.filter(vehicle=vehicle)
        context['vehicle'] = vehicle
        context['path'] = reverse('vehicle_orders', 'custom_admin.urls', args=[vehicle_id])

    elif client_id:
        client = get_object_or_404(Client, pk=client_id)
        orders_q = orders_q.filter(client=client)
        context['client'] = client
        context['path'] = reverse('client_orders', 'custom_admin.urls', args=[client_id])

    elif partner_id:
        partner = get_object_or_404(Partner, pk=partner_id)
        orders_q = orders_q.filter(Q(vehicle_owner=partner) | Q(driver=partner)).distinct()
        context['partner'] = partner
        context['path'] = reverse('partner_orders', 'custom_admin.urls', args=[partner_id])

    elif invoice_id:
        invoice = get_object_or_404(Invoice, pk=invoice_id)
        orders_q = orders_q.filter(invoice=invoice)
        context['invoice'] = invoice
        context['path'] = reverse('invoice_orders', 'custom_admin.urls', args=[invoice_id])

    query = request.GET.get('q')
    filtr = request.GET.get('filter')

    if filtr:
        status = filtr.split('|')[0]
        if status and status in [i[0] for i in ORDER_CHOICES]:
            orders_q = orders_q.filter(status=status)
            context['status'] = status

        from_date = filtr.split('|')[1]
        if from_date:
            from_date = datetime.datetime.strptime(
                from_date, '%Y-%m-%d %H:%M'
            ).replace(tzinfo=datetime.timezone.utc)
            orders_q = orders_q.filter(created_at__gte=from_date)
            context['from_date'] = from_date.strftime('%Y-%m-%d %H:%M')

        to_date = filtr.split('|')[2]
        if to_date:
            to_date = datetime.datetime.strptime(
                to_date, '%Y-%m-%d %H:%M'
            ).replace(tzinfo=datetime.timezone.utc)
            orders_q = orders_q.filter(created_at__lte=to_date)
            context['to_date'] = to_date.strftime('%Y-%m-%d %H:%M')

    if query:
        orders_q = orders_q.filter(Q(id_2__icontains=query)).distinct()

    orders_q = orders_q.order_by('-created_at')
    paginator = Paginator(orders_q, 20)  # Show 20 per page.
    page_number = request.GET.get('page')
    context['orders'] = paginator.get_page(page_number)

    return render(request, 'custom_admin/orders.html', context)


class DeliveryNoteForm(forms.ModelForm):
    delivery_note = forms.ImageField(validators=[validate_file_size], required=False)
    additional_notes = MultipleFileField(validators=[validate_file_size], required=False)

    class Meta:
        model = Order2
        fields = ['delivery_note']

    def clean(self):
        # Ensure at least one delivery note is provided
        if not self.cleaned_data.get('delivery_note') and not self.files.getlist('additional_notes'):
            self.add_error('delivery_note', 'At least one delivery note is required.')
        
        return self.cleaned_data

    def save(self, *args, **kwargs):
        obj = super(DeliveryNoteForm, self).save(commit=False)
        
        # Process the main delivery note
        delivery_notes = []
        if self.cleaned_data.get('delivery_note'):
            jpeg_uploaded_img(obj.delivery_note)
            delivery_notes.append(obj.delivery_note.name)
        
        # Process additional notes
        for file in self.files.getlist('additional_notes'):
            field_file = self.fields['additional_notes'].clean(file)
            jpeg_uploaded_img(field_file)
            delivery_notes.append(field_file.name)
        
        # Save to the JSONField
        obj.delivery_notes = delivery_notes
        return obj


class OrderView(LoginRequiredMixin, UserPassesTestMixin, View):

    def test_func(self):
        return admin_test(self.request.user)

    def get(self, request, pk):
        order = get_object_or_404(Order2, pk=pk)
        drop_offs = OrderDropOff.objects.filter(order=order).order_by('id')
        context = {
            'order': order,
            'google_api_key': settings.GOOGLE_FRONTEND_API_KEY,
            'drop_offs': drop_offs
        }

        # Add driver location data if the order has a driver
        if order.driver:
            latest_location = PartnerLocation.objects.filter(
                partner=order.driver
            ).order_by('-timestamp').first()

            if latest_location:
                context['driver_location'] = {
                    'latitude': float(latest_location.latitude),
                    'longitude': float(latest_location.longitude),
                    'timestamp': latest_location.timestamp.strftime('%Y-%m-%d %H:%M:%S')
                }

        return render(self.request, 'custom_admin/single_order.html', context)

    def post(self, request, pk):
        order = get_object_or_404(Order2, pk=pk)
        intent = self.request.POST['intent']

        if intent == 'assign_vehicle':
            if order.status != 'PROCESSING':
                msg = 'Order not in processing state.'
                return JsonResponse(data={'message': msg}, status=400)

            form = OrderAssignVehicleForm(data=self.request.POST, instance=order)
            if not form.is_valid():
                for key, value in json.loads(form.errors.as_json()).items():
                    for err in value:
                        return JsonResponse(data={'message': err['message']}, status=400)

            vehicle = form.cleaned_data['vehicle']
            partner_pay = form.cleaned_data['partner_pay']

            form = form.save(commit=False)
            form.vehicle_owner = vehicle.owner
            form.driver = vehicle.driver
            form.partner_pay = partner_pay
            form.save()

            messages.success(self.request, f'Order assigned to {vehicle.reg_no}.')
            return JsonResponse(data={'callback': 'reload'}, status=200)

        elif intent == 'close':
            if order.status != 'DELIVERED':
                msg = 'Order not in delivered state.'
                return JsonResponse(data={'message': msg}, status=400)

            # Handle delivery notes
            form = DeliveryNoteForm(data=self.request.POST, files=self.request.FILES, instance=order)
            if not form.is_valid():
                for key, value in json.loads(form.errors.as_json()).items():
                    for err in value:
                        return JsonResponse(data={'message': err['message']}, status=400)

            # Save delivery notes
            form.save()

            # Mark completed
            order.status = 'COMPLETED'
            order.save()

            # Release partner pay
            if order.vehicle_owner and hasattr(order.vehicle_owner, 'user_id'):
                new_wallet_activity(
                    user_id=order.vehicle_owner.user_id,
                    amount=order.partner_pay,
                    event={
                        'remarks': 'Order delivery',
                        'event_type': 'ORDER_DELIVERY',
                        'order_id': order.id_2
                    }
                )

            messages.success(self.request, f'Order closed.')
            return JsonResponse(data={'callback': 'reload'}, status=200)


@login_required(redirect_field_name="")
@user_passes_test(admin_test, redirect_field_name="")
def order_vehicles_view(request, pk):
    order = get_object_or_404(Order2, pk=pk)
    vehicles_q = Vehicle.objects.filter(
        driver__isnull=False, driver_consented=True,
        _type=order.vehicle_type, is_verified=True, is_active=True
    )

    # Search
    query = request.GET.get('q')
    if query:
        vehicles_q = vehicles_q.filter(reg_no__icontains=query).distinct().order_by('reg_no')

    # Paginate
    paginator = Paginator(vehicles_q, 20)  # 20 per page.
    page_number = request.GET.get('page')
    vehicles = paginator.get_page(page_number)

    results = []
    for vehicle in vehicles:
        results.append({
            "id": vehicle.pk,
            "text": vehicle.reg_no
        })

    data = {
        'vehicles': results,
        'has_more': vehicles.has_next(),
    }
    return JsonResponse(data=data, status=200)


class InvoicesView(LoginRequiredMixin, UserPassesTestMixin, View):

    def test_func(self):
        return admin_test(self.request.user)

    def get(self, request):
        invoices_q = Invoice.objects.all()
        context = {}

        query = self.request.GET.get('q')
        filtr = self.request.GET.get('filter')

        if filtr:
            status = filtr.split('|')[0]
            if status:
                if status == 'CLEARED':
                    invoices_q = invoices_q.filter(is_paid=True)

                elif status == 'UNCLEARED':
                    invoices_q = invoices_q.filter(is_paid=False)

                else:
                    return HttpResponse(status=404)

                context['status'] = status

            from_date = filtr.split('|')[1]
            if from_date:
                from_date = datetime.datetime.strptime(
                    from_date, '%Y-%m-%d %H:%M'
                ).replace(tzinfo=datetime.timezone.utc)
                invoices_q = invoices_q.filter(due_date__gte=from_date)
                context['from_date'] = from_date.strftime('%Y-%m-%d %H:%M')

            to_date = filtr.split('|')[2]
            if to_date:
                to_date = datetime.datetime.strptime(
                    to_date, '%Y-%m-%d %H:%M'
                ).replace(tzinfo=datetime.timezone.utc)
                invoices_q = invoices_q.filter(due_date__lte=to_date)
                context['to_date'] = to_date.strftime('%Y-%m-%d %H:%M')

        if query:
            invoices_q = invoices_q.filter(Q(id_2__icontains=query)).distinct()

        invoices = invoices_q.order_by('-created_at')
        paginator = Paginator(invoices, 20)  # 20 per page.
        page_number = self.request.GET.get('page')
        context['invoices'] = paginator.get_page(page_number)

        return render(self.request, 'custom_admin/invoices.html', context)

    def post(self, request):
        intent = self.request.POST['intent']

        if intent == 'clear':
            invoice = get_object_or_404(Invoice, id_2=self.request.POST['invoice'])

            # Mark paid
            Invoice.objects.filter(pk=invoice.pk).update(is_paid=True)
            Order2.objects.filter(invoice=invoice).update(is_paid=True)

            messages.success(self.request, f'Invoice {invoice.id_2} cleared.')
            return JsonResponse(data={'callback': 'reload'}, status=200)

        else:
            raise PermissionDenied


class LoansView(LoginRequiredMixin, UserPassesTestMixin, View):

    def test_func(self):
        return admin_test(self.request.user)

    def get(self, request):
        reqs_q = LoanRequest.objects.order_by('-created_at')
        paginator = Paginator(reqs_q, 20)  # 20 per page.
        page_number = self.request.GET.get('page')
        context = {
            'loans': paginator.get_page(page_number),
            'summary': loans_summary(),
        }
        return render(self.request, 'custom_admin/loans.html', context)

    def post(self, request):
        intent = self.request.POST['intent']

        if intent == 'approve':
            loan = get_object_or_404(LoanRequest, pk=self.request.POST['id'])
            if loan.event['status'] != 'PENDING':
                return JsonResponse({'message': 'Loan not in pending state.'}, status=400)

            payment = approve_loan(loan)
            data = {
                'callback': 'close_modal',
                'modal': 'action-modal',
                'message': 'Loan request accepted for processing.'
            }
            return JsonResponse(data=data, status=200)

        elif intent == 'deny':
            loan = get_object_or_404(LoanRequest, pk=self.request.POST['id'])
            if loan.event['status'] != 'PENDING':
                return JsonResponse({'message': 'Loan not in pending state.'}, status=400)

            event = loan.event
            event['status'] = 'DENIED'
            loan.event = event
            loan.save()

            # Alert user
            transaction.on_commit(lambda: loan_acted_email_task(loan.pk))

            messages.success(self.request, 'Loan denied.')
            return JsonResponse(data={"callback": 'reload'}, status=200)

        else:
            raise PermissionDenied


class DriverLocationsView(LoginRequiredMixin, UserPassesTestMixin, View):

    def test_func(self):
        return admin_test(self.request.user)

    def get(self, request):
        # Get all partners with location data
        partners_with_locations = Partner.objects.filter(
            partnerlocation__isnull=False,
        ).distinct()

        # Get the latest location for each partner
        latest_locations = {}
        from vehicles.models import Vehicle
        from django.conf import settings

        for partner in partners_with_locations:
            latest_location = PartnerLocation.objects.filter(
                partner=partner
            ).order_by('-timestamp').first()

            if latest_location:
                # Get vehicle information for the partner
                vehicle = Vehicle.objects.filter(driver=partner).first()

                latest_locations[partner.pk] = {
                    'partner': partner,
                    'location': latest_location,
                    'in_transit': Order2.objects.filter(
                        driver=partner,
                        status='IN_TRANSIT'
                    ).exists(),
                    'vehicle': vehicle
                }

        context = {
            'partners_with_locations': partners_with_locations,
            'latest_locations': latest_locations,
            'google_api_key': settings.GOOGLE_FRONTEND_API_KEY,
        }

        return render(request, 'custom_admin/driver_locations.html', context)

    def post(self, request):
        # Handle AJAX requests for filtering
        filter_type = request.POST.get('filter_type')

        # Get all partners with location data
        partners_query = Partner.objects.filter(
            partnerlocation__isnull=False,
        ).distinct()

        # Apply filters
        if filter_type == 'in_transit':
            # Get partners who are in transit
            partners_in_transit = Partner.objects.filter(
                id__in=Order2.objects.filter(
                    status='IN_TRANSIT'
                ).values_list('driver', flat=True)
            )
            partners_query = partners_query.filter(id__in=partners_in_transit)
        elif filter_type == 'available':
            # Get partners who are not in transit
            partners_in_transit = Partner.objects.filter(
                id__in=Order2.objects.filter(
                    status='IN_TRANSIT'
                ).values_list('driver', flat=True)
            )
            partners_query = partners_query.exclude(id__in=partners_in_transit)

        # Get the latest location for each partner
        locations_data = []
        from vehicles.models import Vehicle
        from django.conf import settings

        for partner in partners_query:
            latest_location = PartnerLocation.objects.filter(
                partner=partner
            ).order_by('-timestamp').first()

            if latest_location:
                # Determine driver status
                in_transit = Order2.objects.filter(
                    driver=partner,
                    status='IN_TRANSIT'
                ).exists()

                # Check if driver is unavailable (not verified or other conditions)
                unavailable = not partner.verified_driver and not partner.verified_owner

                # Get vehicle information for the partner
                vehicle = Vehicle.objects.filter(driver=partner).first()
                vehicle_type = vehicle._type.name if vehicle and hasattr(vehicle, '_type') and vehicle._type else "N/A"
                vehicle_reg_no = vehicle.reg_no if vehicle else "N/A"

                # Get vehicle type image URL if available
                vehicle_type_image = None
                if vehicle and hasattr(vehicle, '_type') and vehicle._type and hasattr(vehicle._type,
                                                                                       'vehicle_image') and vehicle._type.vehicle_image:
                    vehicle_type_image = vehicle._type.vehicle_image.url

                # Get partner name, ensuring we don't display "None None"
                partner_name = ""
                if hasattr(partner.user, 'full_name') and partner.user.full_name:
                    partner_name = partner.user.full_name
                elif partner.user.get_full_name() and partner.user.get_full_name() != "None None":
                    partner_name = partner.user.get_full_name()
                else:
                    partner_name = partner.user.email

                # Get active orders for this driver
                active_orders = []
                orders = Order2.objects.filter(
                    driver=partner,
                    status__in=['PROCESSING', 'CONFIRMED', 'IN_TRANSIT']
                ).select_related('vehicle_type')

                for order in orders:
                    order_data = {
                        'id': order.pk,
                        'id_2': order.id_2,
                        'status': order.status,
                        'pickup_address': order.pickup_address,
                        'pickup_latlng': order.pickup_latlng,
                        'destination_address': order.destination_address,
                        'destination_latlng': order.destination_latlng,
                        'vehicle_type': order.vehicle_type.name if order.vehicle_type else "N/A",
                        'distance': float(order.distance) if order.distance else 0,
                        'route': order.route
                    }
                    active_orders.append(order_data)

                locations_data.append({
                    'partner_id': partner.pk,
                    'partner_name': partner_name,
                    'latitude': float(latest_location.latitude),
                    'longitude': float(latest_location.longitude),
                    'timestamp': latest_location.timestamp.strftime('%Y-%m-%d %H:%M:%S'),
                    'in_transit': in_transit,
                    'unavailable': unavailable,
                    'vehicle_type': vehicle_type,
                    'vehicle_reg_no': vehicle_reg_no,
                    'vehicle_type_image': vehicle_type_image,
                    'active_orders': active_orders
                })

        return JsonResponse({'locations': locations_data})


@login_required(redirect_field_name="")
@user_passes_test(admin_test, redirect_field_name="")
def driver_location_view(request, pk):
    """
    View to return the latest location for a driver.
    Used for AJAX requests to update driver location on the map.
    """
    partner = get_object_or_404(Partner, pk=pk)

    latest_location = PartnerLocation.objects.filter(
        partner=partner
    ).order_by('-timestamp').first()

    if latest_location:
        location_data = {
            'latitude': float(latest_location.latitude),
            'longitude': float(latest_location.longitude),
            'timestamp': latest_location.timestamp.strftime('%Y-%m-%d %H:%M:%S')
        }
    else:
        location_data = None

    return JsonResponse({'location': location_data})


class QuotesView(LoginRequiredMixin, UserPassesTestMixin, View):
    redirect_field_name = None

    def test_func(self):
        return admin_test(self.request.user)

    def get(self, request):
        logger.info("Fetching quotes")
        try:
            quotes = OrderQuote.objects.all().order_by('created_at')

            # LOG QUOTES FETCHED SIZE
            logger.info(f"Fetched {quotes.count()} quotes")

            context = {
                'quotes': quotes
            }

            return render(request, 'custom_admin/quotes/quotes_list.html', context)
        except Exception as e:
            logger.error(f"Error rendering quotes page: {e}", exc_info=True)
            return HttpResponse("An error occurred. Please check the logs.")


class QuoteDetailView(LoginRequiredMixin, UserPassesTestMixin, View):
    redirect_field_name = None

    def test_func(self):
        return admin_test(self.request.user)

    def get(self, request, quote_id):
        quote = get_object_or_404(OrderQuote, id=quote_id)
        context = {
            'quote': quote
        }
        return render(self.request, 'custom_admin/quotes/quote_detail.html', context)


class QuoteRespondView(LoginRequiredMixin, UserPassesTestMixin, View):
    redirect_field_name = None

    def test_func(self):
        return admin_test(self.request.user)

    def post(self, request, quote_id):
        quote = get_object_or_404(OrderQuote, id=quote_id)

        if quote.status != 'PENDING':
            messages.error(request, 'This quote has already been responded to.')
            return HttpResponseRedirect(f'/quotes/{quote.id}/')

        try:
            price = decimal.Decimal(request.POST.get('price'))
            admin_note = request.POST.get('admin_note', '')

            quote.price = price
            quote.admin_note = admin_note
            quote.status = 'RESPONDED'
            quote.save()

            # Update the order price
            quote.order.price = price
            quote.order.save()

            # Send email notification to client
            send_quote_response_email(quote)

            messages.success(request, 'Quote response sent successfully.')
            return HttpResponseRedirect(f'/quotes/{quote.id}/')

        except (ValueError, decimal.InvalidOperation):
            messages.error(request, 'Invalid price value.')
            return HttpResponseRedirect(f'/quotes/{quote.id}/')


@login_required
@admin_required
def create_order_from_dropoff_view(request):
    """
    Create a new order from a skipped or rescheduled dropoff
    """
    if request.method != 'POST':
        messages.error(request, 'Invalid request method')
        return HttpResponseRedirect('/orders/')
        
    dropoff_id = request.POST.get('dropoff_id')
    if not dropoff_id:
        messages.error(request, 'Missing dropoff ID')
        return HttpResponseRedirect('/orders/')
        
    try:
        dropoff = OrderDropOff.objects.get(id=dropoff_id)
    except OrderDropOff.DoesNotExist:
        messages.error(request, 'Dropoff not found')
        return HttpResponseRedirect('/orders/')
        
    # Create a new order with destination being the skipped/rescheduled dropoff
    original_order = dropoff.order
    new_order = Order2(
        client=original_order.client,
        pickup_address=original_order.pickup_address,  # Use original pickup
        pickup_latlng=original_order.pickup_latlng,
        pickup_contact=original_order.pickup_contact,
        pickup_note=f"Rescheduled from order {original_order.id_2}. Original note: {original_order.pickup_note}",
        destination_address=dropoff.address,  # Use the skipped/rescheduled dropoff as destination
        destination_latlng=dropoff.latlng,
        destination_contact=dropoff.contact,
        destination_note=f"Rescheduled from order {original_order.id_2}. Skip reason: {dropoff.skip_reason}. Original note: {dropoff.note}",
        vehicle_type=original_order.vehicle_type,
        distance=0,  # Will be calculated later or manually updated
        status='PENDING'
    )
    
    # Set rescheduled date if specified
    if dropoff.status == 'RESCHEDULED' and dropoff.rescheduled_date:
        new_order.pickup_date = dropoff.rescheduled_date
    
    new_order.save()
    
    messages.success(request, f'New order created from skipped/rescheduled dropoff: Order {new_order.id_2}')
    return HttpResponseRedirect(f'/orders/{new_order.pk}/')


def create_order_from_dropoff(dropoff):
    """
    Helper function to create a new order from a dropoff
    Returns the newly created order or None if failed
    """
    logger = logging.getLogger(__name__)
    
    original_order = dropoff.order
    
    # First, calculate distance using the original order's data
    distance = 0
    route_data = None
    est_duration = None
    
    try:
        # Try to calculate route and distance before creating the order
        from orders.utils import get_order_route
        
        # Prepare data for route calculation
        route_data_payload = {
            'origin': original_order.pickup_latlng,
            'destination': dropoff.latlng,
            'waypoints': [],  # No dropoffs for the new order
            'vehicle_type': original_order.vehicle_type.code if original_order.vehicle_type else None,
            'travel_mode': original_order.vehicle_type.travel_mode if original_order.vehicle_type else 'driving',
            'client_id': original_order.client.id if original_order.client else None
        }
        
        # Calculate route
        route_result = get_order_route(route_data_payload)
        
        if route_result and 'distanceKm' in route_result:
            # Get distance in km
            distance = route_result['distanceKm']
            route_data = route_result
            
            # Ensure polyline exists in route data
            if 'polyline' not in route_data or not route_data['polyline']:
                # Try to generate a polyline using the Google Maps Directions API
                try:
                    # Import required modules
                    import requests
                    from django.conf import settings
                    
                    # Get Google Maps API key
                    api_key = settings.GOOGLE_MAPS_API_KEY
                    
                    # Parse latlng strings
                    origin_lat, origin_lng = original_order.pickup_latlng.split(',')
                    dest_lat, dest_lng = dropoff.latlng.split(',')
                    
                    # Construct URL for Directions API
                    url = f"https://maps.googleapis.com/maps/api/directions/json?origin={origin_lat},{origin_lng}&destination={dest_lat},{dest_lng}&key={api_key}"
                    
                    # Make request
                    response = requests.get(url)
                    directions_data = response.json()
                    
                    # Extract polyline if available
                    if directions_data['status'] == 'OK':
                        polyline = directions_data['routes'][0]['overview_polyline']['points']
                        route_data['polyline'] = polyline
                        logger.info(f"Successfully generated polyline for route")
                    else:
                        # If Directions API fails, use an empty polyline
                        route_data['polyline'] = ""
                        logger.warning(f"Could not generate polyline from Directions API. Status: {directions_data['status']}")
                except Exception as e:
                    # If polyline generation fails, use an empty string
                    route_data['polyline'] = ""
                    logger.error(f"Error generating polyline for route: {e}")
            
            # Convert duration string to proper DurationField value
            if 'duration' in route_result:
                duration_str = route_result['duration']
                # Duration is in format 's' where s is seconds
                if duration_str.endswith('s'):
                    seconds = int(duration_str[:-1])  # Remove 's' and convert to int
                    # Convert to proper duration object (timedelta)
                    est_duration = datetime.timedelta(seconds=seconds)
            
            logger.info(f"Route calculation successful. Distance: {distance}km, Duration: {est_duration}")
        else:
            # If route calculation doesn't return proper data, use original order's values
            distance = original_order.distance or 1  # Ensure not zero
            est_duration = original_order.est_duration  # Use original duration
            
            # Use original order's route data as fallback if available
            if original_order.route and isinstance(original_order.route, dict):
                route_data = original_order.route.copy()  # Use a copy to avoid modifying original
                
                # Ensure polyline exists
                if 'polyline' not in route_data or not route_data['polyline']:
                    route_data['polyline'] = ""  # Empty polyline is better than None
            else:
                # Create a minimal route object with an empty polyline
                route_data = {
                    "polyline": "",  # Empty polyline is better than None
                    "distanceKm": distance,
                    "duration": f"{int(est_duration.total_seconds()) if est_duration else 0}s"
                }
            
            logger.warning(f"Route calculation didn't return valid distance for rescheduled dropoff. Using original values.")
    except Exception as e:
        # If route calculation fails, use the original order's values as a fallback
        distance = original_order.distance or 1  # Ensure not zero
        est_duration = original_order.est_duration  # Use original duration
        
        # Create a minimal route object with an empty polyline if original order's route isn't available
        if original_order.route and isinstance(original_order.route, dict):
            route_data = original_order.route.copy()  # Use a copy to avoid modifying original
            
            # Ensure polyline exists
            if 'polyline' not in route_data or not route_data['polyline']:
                route_data['polyline'] = ""  # Empty polyline is better than None
        else:
            # Create a minimal route object with an empty polyline
            route_data = {
                "polyline": "",  # Empty polyline is better than None
                "distanceKm": distance,
                "duration": f"{int(est_duration.total_seconds()) if est_duration else 0}s"
            }
        
        logger.error(f"Error calculating route for rescheduled dropoff: {e}")
    
    # Ensure route_data has a polyline key
    if route_data and not route_data.get("polyline"):
        route_data["polyline"] = ""
    
    # Then, calculate price
    price = 0
    rate_per_km = original_order.rate_per_km or decimal.Decimal('100.00')  # Ensure not zero
    
    try:
        # Import necessary models for pricing
        from accounts.models import ClientRate, ZoneBasedPricing
        from decimal import Decimal
        
        client = original_order.client
        
        # First check if we can copy pricing details from the original order
        if original_order.price and original_order.rate_per_km:
            # Adjust price proportionally based on the new distance
            if original_order.distance and original_order.distance > 0:
                distance_ratio = Decimal(distance) / Decimal(original_order.distance)
                price = original_order.price * distance_ratio
                rate_per_km = original_order.rate_per_km
            else:
                # If original distance is zero, just use the original price
                price = original_order.price
                rate_per_km = original_order.rate_per_km
        else:
            # Try to find a client rate that matches this order
            client_rates = ClientRate.objects.filter(
                client=client,
                vehicle_type=original_order.vehicle_type
            ).order_by('-created_at')
            
            if client_rates.exists():
                client_rate = client_rates.first()
                
                # Calculate price based on the pricing model
                if client_rate.model_type == 'distance':
                    # Distance-based pricing
                    rate_per_km = client_rate.distance_pricing.rate_per_km
                    price = Decimal(distance) * rate_per_km
                    
                elif client_rate.model_type == 'zone':
                    # Zone-based pricing
                    # This would require more complex logic to determine the zone
                    # For now, we'll use a default rate
                    price = client_rate.base_price or Decimal('100.00')
                    
                elif client_rate.model_type == 'point':
                    # Point-based pricing with a base price
                    price = client_rate.base_price or Decimal('100.00')
            else:
                # No client rate found, use default rates
                # This should be updated to match your business logic for default pricing
                default_rate_per_km = Decimal('100.00')  # Default rate per km
                rate_per_km = default_rate_per_km
                price = Decimal(distance) * default_rate_per_km
    
    except Exception as e:
        # If pricing calculation fails, use the original order's price
        logger.error(f"Error calculating price for rescheduled dropoff: {e}")
        price = original_order.price or Decimal('100.00')  # Ensure not zero
        rate_per_km = original_order.rate_per_km or Decimal('100.00')  # Ensure not zero
    
    # Now create the order with all required values pre-calculated
    try:
        new_order = Order2(
            client=original_order.client,
            pickup_address=original_order.pickup_address,  # Use original pickup
            pickup_latlng=original_order.pickup_latlng,
            pickup_contact=original_order.pickup_contact,
            pickup_note=f"Rescheduled from order {original_order.id_2}. Original note: {original_order.pickup_note or ''}",
            destination_address=dropoff.address,  # Use the skipped/rescheduled dropoff as destination
            destination_latlng=dropoff.latlng,
            destination_contact=dropoff.contact,
            destination_note=f"Rescheduled from order {original_order.id_2}. Skip reason: {dropoff.skip_reason or ''}. Original note: {dropoff.note or ''}",
            vehicle_type=original_order.vehicle_type,
            status='PENDING',
            # All required fields now have values
            distance=distance,
            rate_per_km=rate_per_km,
            price=price,
            route=route_data,
            est_duration=est_duration
        )
        
        # Set rescheduled date if specified
        if dropoff.status == 'RESCHEDULED' and dropoff.rescheduled_date:
            new_order.pickup_date = dropoff.rescheduled_date
        
        # Save with all required fields already populated
        new_order.save()
        
        logger.info(f"Successfully created new order {new_order.id_2} from dropoff {dropoff.id}")
        return new_order
    
    except Exception as e:
        logger.error(f"Failed to create order from dropoff: {e}")
        return None
