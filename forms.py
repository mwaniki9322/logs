import decimal

from django import forms
from django.core.exceptions import ValidationError

from accounts.models import Client, Partner, User, ClientRate, DistanceBasedPricing, ZoneBasedPricing, PointBasedPricing, DedicatedVehiclePricing
from orders.models import Order2
from vehicles.models import Vehicle, VehicleType


class UpdateClientForm(forms.ModelForm):
    can_pay_later = forms.BooleanField(required=False)
    is_verified = forms.BooleanField(required=False)

    class Meta:
        model = Client
        fields = ['_type', 'can_pay_later', 'is_verified']


class UpdatePartnerForm(forms.ModelForm):
    verified_owner = forms.BooleanField(required=False)
    verified_driver = forms.BooleanField(required=False)

    class Meta:
        model = Partner
        fields = ['_type', 'verified_owner', 'verified_driver']


class UpdateVehicleForm(forms.ModelForm):
    is_verified = forms.BooleanField(required=False)

    class Meta:
        model = Vehicle
        fields = ['is_verified']


class VehicleTypeForm(forms.ModelForm):
    rate_per_km = forms.DecimalField(
        min_value=1, decimal_places=2, max_digits=13
    )
    auto_assign = forms.BooleanField(required=False)
    max_distance = forms.DecimalField(
        min_value=1, decimal_places=2, max_digits=13, required=False
    )
    vehicle_image = forms.FileField(required=False)
    allow_deny_orders = forms.BooleanField(required=False)

    class Meta:
        model = VehicleType
        fields = ['name', 'travel_mode', 'rate_per_km', 'auto_assign', 'max_distance', 'vehicle_image',
                  'allow_deny_orders']

    def clean(self):
        cleaned_data = super().clean()
        auto_assign = cleaned_data.get('auto_assign')
        max_distance = cleaned_data.get('max_distance')

        if auto_assign and not max_distance:
            self.add_error('max_distance', 'Maximum distance is required when auto-assign is enabled')

        return cleaned_data


class UpdateUserForm(forms.ModelForm):
    class Meta:
        model = User
        fields = ['is_active', 'is_staff']


class ChangePasswordForm(forms.Form):
    new_password1 = forms.CharField(max_length=254)
    new_password2 = forms.CharField(max_length=254)

    def clean(self):
        cleaned_data = super(ChangePasswordForm, self).clean()
        new_password1 = cleaned_data.get('new_password1')
        new_password2 = cleaned_data.get('new_password2')

        if new_password1 != new_password2:
            self.add_error('new_password2', 'Passwords do not match.')


class OrderAssignVehicleForm(forms.ModelForm):
    partner_pay = forms.DecimalField(
        max_digits=5, decimal_places=2, max_value=100
    )

    class Meta:
        model = Order2
        fields = ['vehicle', 'partner_pay']

    def clean_vehicle(self):
        vehicle = self.cleaned_data.get('vehicle')
        if not vehicle:
            raise ValidationError('Vehicle is required.')

        available = Vehicle.objects.filter(
            pk=vehicle.pk, driver__isnull=False, driver_consented=True,
            _type=self.instance.vehicle_type, is_verified=True, is_active=True
        ).exists()
        is_busy = Order2.objects.filter(
            vehicle=vehicle, status__in=['PROCESSING', 'CONFIRMED', 'IN_TRANSIT', 'DELIVERED']
        ).exclude(pk=self.instance.pk).exists()

        if available and not is_busy:
            return vehicle
        else:
            raise ValidationError('Vehicle not available for delivery.')

    def clean_partner_pay(self):
        partner_pay = self.cleaned_data.get('partner_pay')
        if not partner_pay:
            raise ValidationError('Partner pay percentage is required.')

        if partner_pay < decimal.Decimal('0.01') or partner_pay > 100:
            raise ValidationError('Partner percentage out of range.')

        partner_pay = ((partner_pay * self.instance.price) / 100).quantize(
            decimal.Decimal('.01'), rounding=decimal.ROUND_UP
        )
        return partner_pay



# New base form for all pricing models
class ClientRateForm(forms.ModelForm):
    model_type = forms.ChoiceField(
        choices=ClientRate.TYPE_CHOICES,
        widget=forms.RadioSelect
    )
    number_of_loaders = forms.IntegerField(min_value=0, required=False)
    cost_per_loader = forms.DecimalField(min_value=0, required=False)

    class Meta:
        model = ClientRate
        fields = ['model_type', 'vehicle_type', 'number_of_loaders', 'cost_per_loader']

    def __init__(self, *args, **kwargs):
        self.client = kwargs.pop("client")  # store client
        super().__init__(*args, **kwargs)

    def clean_vehicle_type(self):
        vehicle_type = self.cleaned_data.get('vehicle_type')
        model_type = self.cleaned_data.get('model_type')

        if ClientRate.objects.filter(
                vehicle_type=vehicle_type,
                client=self.client,
                model_type=model_type
        ).exists():
            # Exists
            raise ValidationError(f'{model_type.capitalize()} pricing model already exists for this vehicle type.')

        return vehicle_type

    def save(self, *args, **kwargs):
        obj = super().save(commit=False)
        obj.client = self.client
        obj.name = f"{self.client.user.full_name}'s {obj.get_model_type_display()}"
        obj.save()

        # Handle the specific pricing type fields
        model_type = self.cleaned_data.get('model_type')

        if model_type == 'distance':
            DistanceBasedPricing.objects.create(
                pricing_model=obj,
                base_rate=self.cleaned_data.get('base_rate'),
                base_distance=self.cleaned_data.get('base_distance'),
                cost_extra_km=self.cleaned_data.get('cost_extra_km')
            )
        elif model_type == 'zone':
            zone_pricing = ZoneBasedPricing.objects.create(
                pricing_model=obj,
            )

            # Process zones from form data
            zone_names = self.data.getlist('zone_names[]')
            zone_min_distances = self.data.getlist('zone_min_distances[]')
            zone_max_distances = self.data.getlist('zone_max_distances[]')
            zone_rates = self.data.getlist('zone_rates[]')

            zones = []
            for i in range(len(zone_names)):
                if zone_names[i] and zone_min_distances[i] and zone_max_distances[i] and zone_rates[i]:
                    zones.append({
                        'name': zone_names[i],
                        'min_distance': float(zone_min_distances[i]),
                        'max_distance': float(zone_max_distances[i]),
                        'price': float(zone_rates[i])
                    })

            zone_pricing.zones = zones
            zone_pricing.save()
        elif model_type == 'point-based':
            PointBasedPricing.objects.create(
                pricing_model=obj,
                service_delivery_type=self.cleaned_data.get('service_delivery_type')
            )
        elif model_type == 'dedicated':
            DedicatedVehiclePricing.objects.create(
                pricing_model=obj,
                billing_period=self.cleaned_data.get('billing_period'),
                rate=self.cleaned_data.get('rate')
            )

        return obj


# For dedicated vehicle pricing specifically
class DedicatedVehiclePricingForm(ClientRateForm):
    billing_period = forms.ChoiceField(
        choices=DedicatedVehiclePricing.BILLING_PERIOD_CHOICES,
        widget=forms.RadioSelect,
        initial="monthly"
    )
    rate = forms.DecimalField(
        min_value=0.01,
        help_text="Amount to charge per billing period"
    )
    
    class Meta(ClientRateForm.Meta):
        fields = ClientRateForm.Meta.fields + ['billing_period', 'rate']


# For distance-based pricing specifically
class DistanceBasedPricingForm(ClientRateForm):
    base_rate = forms.DecimalField(min_value=0.01)
    base_distance = forms.DecimalField(min_value=0.01)
    cost_extra_km = forms.DecimalField(min_value=0.01)

    class Meta(ClientRateForm.Meta):
        fields = ClientRateForm.Meta.fields + ['base_rate', 'base_distance', 'cost_extra_km']


# For zone-based pricing specifically
class ZoneBasedPricingForm(ClientRateForm):
    # Remove the base_rate field - it's not needed for zone-based pricing

    class Meta(ClientRateForm.Meta):
        # Don't include base_rate in fields
        fields = ClientRateForm.Meta.fields  # Just inherit fields from parent form


# For point-based pricing specifically
class PointBasedPricingForm(ClientRateForm):
    service_delivery_type = forms.ChoiceField(
        choices=PointBasedPricing.DELIVERY_TYPE_CHOICES,
        widget=forms.RadioSelect,
        required=False
    )
    
    class Meta(ClientRateForm.Meta):
        fields = ClientRateForm.Meta.fields + ['service_delivery_type']


# Edit form for all pricing models
class EditClientRateForm(forms.ModelForm):
    model_type = forms.ChoiceField(
        choices=ClientRate.TYPE_CHOICES,
        widget=forms.RadioSelect
    )
    number_of_loaders = forms.IntegerField(min_value=0, required=False)
    cost_per_loader = forms.DecimalField(min_value=0, required=False)
    base_rate = forms.DecimalField(min_value=0)

    # Optional fields for distance-based pricing
    base_distance = forms.DecimalField(min_value=0.01, required=False)
    cost_extra_km = forms.DecimalField(min_value=0.01, required=False)
    
    # Optional field for point-based pricing
    service_delivery_type = forms.ChoiceField(
        choices=PointBasedPricing.DELIVERY_TYPE_CHOICES,
        required=False
    )
    
    # Optional fields for dedicated pricing
    billing_period = forms.ChoiceField(
        choices=DedicatedVehiclePricing.BILLING_PERIOD_CHOICES,
        required=False
    )
    rate = forms.DecimalField(min_value=0.01, required=False)

    class Meta:
        model = ClientRate
        fields = ['model_type', 'vehicle_type', 'number_of_loaders', 'cost_per_loader',
                  'base_rate', 'base_distance', 'cost_extra_km', 'service_delivery_type',
                  'billing_period', 'rate']

    def clean(self):
        cleaned_data = super().clean()
        model_type = cleaned_data.get('model_type')

        # Only validate distance-based fields if distance model is selected
        if model_type == 'distance':
            base_distance = cleaned_data.get('base_distance')
            cost_extra_km = cleaned_data.get('cost_extra_km')

            if base_distance is None:
                self.add_error('base_distance', 'This field is required for distance-based pricing.')

            if cost_extra_km is None:
                self.add_error('cost_extra_km', 'This field is required for distance-based pricing.')

        # Validate dedicated pricing fields
        elif model_type == 'dedicated':
            billing_period = cleaned_data.get('billing_period')
            rate = cleaned_data.get('rate')

            if not billing_period:
                self.add_error('billing_period', 'This field is required for dedicated vehicle pricing.')

            if rate is None:
                self.add_error('rate', 'This field is required for dedicated vehicle pricing.')

        # For zone-based and point-based pricing, we don't need to validate these fields
        elif model_type in ['zone', 'point-based']:
            # Remove any errors for these fields as they're not used in zone or point-based model
            if 'base_distance' in self._errors:
                del self._errors['base_distance']
            if 'cost_extra_km' in self._errors:
                del self._errors['cost_extra_km']
                

        return cleaned_data
        
        

    def clean_vehicle_type(self):
        vehicle_type = self.cleaned_data.get('vehicle_type')
        model_type = self.cleaned_data.get('model_type')

        if ClientRate.objects.filter(
                vehicle_type=vehicle_type,
                client=self.instance.client,
                model_type=model_type
        ).exclude(pk=self.instance.pk).exists():
            # Exists
            raise ValidationError(f'{model_type.capitalize()} pricing model already exists for this vehicle type.')

        return vehicle_type

    def save(self, *args, **kwargs):
        obj = super().save(commit=False)
        original_model_type = ClientRate.objects.get(pk=obj.pk).model_type
        new_model_type = self.cleaned_data.get('model_type')

        # Update basic pricing model fields
        obj.name = f"{obj.client.user.full_name}'s {obj.get_model_type_display()}"
        obj.save()

        # Handle pricing type change
        if original_model_type != new_model_type:
            # Delete old pricing specific models
            if original_model_type == 'distance':
                DistanceBasedPricing.objects.filter(pricing_model=obj).delete()
            elif original_model_type == 'zone':
                ZoneBasedPricing.objects.filter(pricing_model=obj).delete()
            elif original_model_type == 'point-based':
                PointBasedPricing.objects.filter(pricing_model=obj).delete()
            elif original_model_type == 'dedicated':
                DedicatedVehiclePricing.objects.filter(pricing_model=obj).delete()
                

            # Create new pricing specific model
            if new_model_type == 'distance':
                DistanceBasedPricing.objects.create(
                    pricing_model=obj,
                    base_rate=self.cleaned_data.get('base_rate'),
                    base_distance=self.cleaned_data.get('base_distance'),
                    cost_extra_km=self.cleaned_data.get('cost_extra_km')
                )
            elif new_model_type == 'zone':
                zone_pricing = ZoneBasedPricing.objects.create(
                    pricing_model=obj,
                    base_rate=self.cleaned_data.get('base_rate')
                )

                # Process zones from form data
                zone_names = self.data.getlist('zone_names[]')
                zone_min_distances = self.data.getlist('zone_min_distances[]')
                zone_max_distances = self.data.getlist('zone_max_distances[]')
                zone_rates = self.data.getlist('zone_rates[]')

                zones = []
                for i in range(len(zone_names)):
                    if zone_names[i] and zone_min_distances[i] and zone_max_distances[i] and zone_rates[i]:
                        zones.append({
                            'name': zone_names[i],
                            'min_distance': float(zone_min_distances[i]),
                            'max_distance': float(zone_max_distances[i]),
                            'price': float(zone_rates[i])
                        })

                zone_pricing.zones = zones
                zone_pricing.save()
            elif new_model_type == 'point-based':
                PointBasedPricing.objects.create(
                    pricing_model=obj,
                    service_delivery_type=self.cleaned_data.get('service_delivery_type')
                )
            elif new_model_type == 'dedicated':
                DedicatedVehiclePricing.objects.create(
                    pricing_model=obj,
                    billing_period=self.cleaned_data.get('billing_period'),
                    rate=self.cleaned_data.get('rate')
                )
        else:
            # Update existing pricing models
            if new_model_type == 'distance':
                distance_pricing = DistanceBasedPricing.objects.get(pricing_model=obj)
                distance_pricing.base_rate = self.cleaned_data.get('base_rate')
                distance_pricing.base_distance = self.cleaned_data.get('base_distance')
                distance_pricing.cost_extra_km = self.cleaned_data.get('cost_extra_km')
                distance_pricing.save()
            elif new_model_type == 'zone':
                zone_pricing = ZoneBasedPricing.objects.get(pricing_model=obj)
                zone_pricing.base_rate = self.cleaned_data.get('base_rate')

                # Process zones from form data
                zone_names = self.data.getlist('zone_names[]')
                zone_min_distances = self.data.getlist('zone_min_distances[]')
                zone_max_distances = self.data.getlist('zone_max_distances[]')
                zone_rates = self.data.getlist('zone_rates[]')

                zones = []
                for i in range(len(zone_names)):
                    if zone_names[i] and zone_min_distances[i] and zone_max_distances[i] and zone_rates[i]:
                        zones.append({
                            'name': zone_names[i],
                            'min_distance': float(zone_min_distances[i]),
                            'max_distance': float(zone_max_distances[i]),
                            'price': float(zone_rates[i])
                        })

                zone_pricing.zones = zones
                zone_pricing.save()
            elif new_model_type == 'point-based':
                point_pricing = PointBasedPricing.objects.get(pricing_model=obj)
                point_pricing.service_delivery_type = self.cleaned_data.get('service_delivery_type')
                point_pricing.save()
            elif new_model_type == 'dedicated':
                dedicated_pricing = DedicatedVehiclePricing.objects.get(pricing_model=obj)
                dedicated_pricing.billing_period = self.cleaned_data.get('billing_period')
                dedicated_pricing.rate = self.cleaned_data.get('rate')
                dedicated_pricing.save()

        return obj