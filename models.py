from decimal import Decimal

from django.conf import settings
from django.contrib.auth.base_user import BaseUserManager
from django.contrib.auth.models import AbstractUser
from django.core.files.storage import storages
from django.db import models
from django.db.models import Q, JSONField
from django.utils import timezone

from utils.utils import secrets_unique_id_2, VERIFICATION_DOCS

protected_fs = storages["private"]


class Organization(models.Model):
    name = models.CharField(max_length=200)
    created_at = models.DateTimeField(auto_now_add=True)
    
    def __str__(self):
        return self.name
    
    def get_admin(self):
        """Get the organization admin user"""
        return self.users.filter(is_org_admin=True).first()


class UserManager(BaseUserManager):
    """
    User model manager where email is the unique identifier
    """

    def create_user(self, email, password=None, **extra_fields):
        """
        Creates and saves a user
        """
        if not email:
            raise ValueError('Email not supplied')

        user = self.model(
            email=self.normalize_email(email),
            **extra_fields
        )
        user.set_password(password)
        user.save(using=self._db)
        return user

    def create_superuser(self, email, password=None, **extra_fields):
        """
        Creates and saves a superuser
        """
        user = self.create_user(
            email=email,
            password=password,
            **extra_fields
        )
        user.is_staff = True
        user.is_superuser = True
        user.save(using=self._db)
        return user


class User(AbstractUser):
    first_name = None
    last_name = None
    username = None
    email = models.EmailField(max_length=255, unique=True)
    phone_number = models.CharField(max_length=50, unique=True, null=True)
    full_name = models.CharField(max_length=200, null=True)
    wallet_bal = models.DecimalField(max_digits=13, decimal_places=2, default=Decimal('0.00'))
    id_2 = models.CharField(max_length=50, unique=True, editable=False)
    pic = models.ImageField(upload_to='users_pics/%Y/%m/%d/', null=True)
    
    # Organization fields
    organization = models.ForeignKey(Organization, on_delete=models.CASCADE, related_name='users', null=True, blank=True)
    is_org_admin = models.BooleanField(default=False)

    objects = UserManager()
    USERNAME_FIELD = 'email'
    REQUIRED_FIELDS = []

    def save(self, *args, **kwargs):
        # Save id_2 on create
        if not self.id_2:
            self.id_2 = secrets_unique_id_2(model_name=self.__class__, length=16)

        super(User, self).save()

    def get_type(self):
        if Client.objects.filter(user=self).exists():
            return 'client'

        elif Partner.objects.filter(user=self).exists():
            return 'partner'

        elif self.is_staff:
            return 'staff'

        else:
            return None

    def get_pic(self):
        if self.pic:
            return self.pic.url
        else:
            if settings.DEBUG:
                return f'{settings.STATIC_URL}images/no-image-person.jpg'
            else:
                return (f'https://{settings.AWS_S3_CUSTOM_DOMAIN}/'
                        f'{settings.AWS_STATIC_LOCATION}/images/no-image-person.jpg')


class Client(models.Model):
    TYPE_CHOICES = (
        ("company", "Company"),
        ("individual", "Individual"),
    )
    _type = models.CharField(max_length=50, choices=TYPE_CHOICES)
    user = models.OneToOneField(User, on_delete=models.CASCADE)
    can_pay_later = models.BooleanField(default=False)
    is_verified = models.BooleanField(default=False)
    
    # Organization field
    is_primary = models.BooleanField(default=True)

    def __str__(self):
        return self.user.email

    def get_type(self):
        return self._type

    def can_place_order(self):
        from orders.models import Invoice
        now = timezone.now()

        if self._type == 'company' and not self.is_verified:
            # Company not verified
            return False, 'Company needs to be verified to place an order.'

        # Check unpaid invoices
        if Invoice.objects.filter(
                client=self, is_paid=False, due_date__lte=now
        ).exists():
            return False, 'Please clear your unpaid due invoices to place an order.'

        return True, None

    def total_orders(self):
        from orders.models import Order2
        return Order2.objects.filter(client=self).exclude(status='CANCELLED').count()


class ClientDocument(models.Model):
    client = models.ForeignKey(Client, on_delete=models.CASCADE)
    file = models.FileField(
        upload_to='clients_docs/%Y/%m/%d/',
        storage=protected_fs
    )
    is_verified = models.BooleanField(default=False)
    _type = models.CharField(max_length=50, choices=tuple(list(dict.fromkeys(VERIFICATION_DOCS['company']))))
    id_2 = models.CharField(max_length=50, unique=True, editable=False)

    def __str__(self):
        return f'Client doc {self.pk}'

    def save(self, *args, **kwargs):
        # Save id_2 on create
        if not self.id_2:
            self.id_2 = secrets_unique_id_2(model_name=self.__class__, length=20)

        super(ClientDocument, self).save()


class ClientRate(models.Model):
    TYPE_CHOICES = (
        ("distance", "Distance Based"),
        ("zone", "Zone Based"),
        ("point-based", "Point-Based"),
        ("dedicated", "Dedicated Vehicle"),# added dedicated model
    )
    model_type = models.CharField(max_length=50, choices=TYPE_CHOICES)
    client = models.ForeignKey(Client, on_delete=models.CASCADE, related_name='pricing_models')
    vehicle_type = models.ForeignKey('vehicles.VehicleType', on_delete=models.CASCADE, null=True)

    # Common loader fields
    number_of_loaders = models.IntegerField(default=0, blank=True)
    cost_per_loader = models.DecimalField(max_digits=13, decimal_places=2, default=Decimal('0.00'), blank=True)

    class Meta:
        unique_together = ['client', 'vehicle_type']

    def __str__(self):
        return f"{self.client} - {self.get_model_type_display()} "


class DistanceBasedPricing(models.Model):
    pricing_model = models.OneToOneField(ClientRate, on_delete=models.CASCADE, related_name='distance_pricing')
    base_rate = models.DecimalField(max_digits=13, decimal_places=2)
    base_distance = models.DecimalField(max_digits=7, decimal_places=2)
    cost_extra_km = models.DecimalField(max_digits=13, decimal_places=2)

    def __str__(self):
        return f"Distance pricing for {self.pricing_model}"


# or in newer Django:
# from django.db.models import JSONField

class ZoneBasedPricing(models.Model):
    pricing_model = models.OneToOneField(ClientRate, on_delete=models.CASCADE, related_name='zone_pricing')

    # JSON structure for zones:
    # [
    #   {
    #     "name": "Zone 1",
    #     "min_distance": 0.0,
    #     "max_distance": 5.0,
    #     "rate_per_km": 10.0
    #   },
    #   {
    #     "name": "Zone 2",
    #     "min_distance": 5.0,
    #     "max_distance": 10.0,
    #     "rate_per_km": 8.0
    #   },
    #   ...
    # ]
    zones = JSONField(default=list)

    def __str__(self):
        return f"Zone pricing for {self.pricing_model}"

    def get_applicable_zone(self, distance):
        """Find the applicable zone for a given distance"""
        for zone in self.zones:
            if zone['min_distance'] <= distance <= zone['max_distance']:
                return zone
        return None


class PointBasedPricing(models.Model):
    DELIVERY_TYPE_CHOICES = (
        ("dedicated", "Dedicated"),  # Vehicle exclusively for one client
        ("on-demand", "On-Demand"),  # Transport provided when needed
        ("shared", "Shared"),        # Multiple deliveries combined for cost-sharing
        ("express", "Express"),      # Faster, priority deliveries at a premium rate
    )
    
    pricing_model = models.OneToOneField(ClientRate, on_delete=models.CASCADE, related_name='point_pricing')
    service_delivery_type = models.CharField(max_length=50, choices=DELIVERY_TYPE_CHOICES)
    
    def __str__(self):
        return f"Point-based pricing for {self.pricing_model}"
    

class DedicatedVehiclePricing(models.Model):#added dedicated pricing model
    BILLING_PERIOD_CHOICES = (
        ("hourly", "Hourly"),
        ("daily", "Daily"),
        ("monthly", "Monthly"),
    )
    
    pricing_model = models.OneToOneField(ClientRate, on_delete=models.CASCADE, related_name='dedicated_pricing')
    billing_period = models.CharField(max_length=20, choices=BILLING_PERIOD_CHOICES, default="monthly")
    rate = models.DecimalField(max_digits=13, decimal_places=2)
    
    def __str__(self):
        return f"Dedicated pricing for {self.pricing_model} - {self.get_billing_period_display()}: {self.rate}"


class DedicatedVehicleBooking(models.Model):#dedicated vehicle choices
    STATUS_CHOICES = (
        ("active", "Active"),
        ("pending_payment", "Pending Payment"),
        ("expired", "Expired"),
        ("cancelled", "Cancelled"),
    )
    
    client = models.ForeignKey(Client, on_delete=models.CASCADE, related_name='dedicated_bookings')
    pricing_model = models.ForeignKey(ClientRate, on_delete=models.CASCADE)
    vehicle_type = models.ForeignKey('vehicles.VehicleType', on_delete=models.CASCADE)
    
    # Booking details
    start_date = models.DateTimeField()
    end_date = models.DateTimeField()
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="pending_payment")
    
    # Payment details
    total_amount = models.DecimalField(max_digits=13, decimal_places=2)
    paid_amount = models.DecimalField(max_digits=13, decimal_places=2, default=Decimal('0.00'))
    payment_due_date = models.DateTimeField(null=True, blank=True)
    
    # Metadata
    id_2 = models.CharField(max_length=50, unique=True, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    
    def save(self, *args, **kwargs):
        if not self.id_2:
            self.id_2 = secrets_unique_id_2(model_name=self.__class__, length=16)
        super().save(*args, **kwargs)
    
    def __str__(self):
        return f"Dedicated booking {self.id_2} - {self.client}"
    
    def is_active(self):
        now = timezone.now()
        return (self.status == "active" and 
                self.start_date <= now <= self.end_date)


class DedicatedVehicleAssignment(models.Model):
    booking = models.ForeignKey(DedicatedVehicleBooking, on_delete=models.CASCADE, related_name='assignments')
    vehicle = models.ForeignKey('vehicles.Vehicle', on_delete=models.CASCADE)
    assigned_at = models.DateTimeField(auto_now_add=True)
    is_active = models.BooleanField(default=True)
    
    class Meta:
        unique_together = ['booking', 'vehicle']
    
    def __str__(self):
        return f"Vehicle {self.vehicle} assigned to booking {self.booking.id_2}"


class Partner(models.Model):
    user = models.OneToOneField(User, on_delete=models.CASCADE)

    TYPE_CHOICES = (
        ("vehicle_owner", "Vehicle owner"),
        ("driver", "Driver"),
    )
    _type = models.CharField(max_length=50, choices=TYPE_CHOICES)
    verified_owner = models.BooleanField(default=False)
    verified_driver = models.BooleanField(default=False)

    def __str__(self):
        return self.user.email

    def get_type(self):
        return self._type

    def total_orders(self):
        from orders.models import Order2
        return Order2.objects.filter(
            Q(vehicle_owner=self) | Q(driver=self)
        ).exclude(status='CANCELLED').distinct().count()

    def total_vehicles(self):
        from vehicles.models import Vehicle
        return Vehicle.objects.filter(Q(owner=self) | Q(driver=self)).distinct().count()


PARTNER_DOCS_CHOICES = tuple(list(dict.fromkeys(VERIFICATION_DOCS['driver'] + VERIFICATION_DOCS['vehicle_owner'])))


class PartnerDocument(models.Model):
    partner = models.ForeignKey(Partner, on_delete=models.CASCADE)
    file = models.FileField(
        upload_to='partners_docs/%Y/%m/%d/',
        storage=protected_fs
    )
    is_verified = models.BooleanField(default=False)
    _type = models.CharField(max_length=50, choices=PARTNER_DOCS_CHOICES)
    id_2 = models.CharField(max_length=50, unique=True, editable=False)

    def __str__(self):
        return f'Partner doc {self.pk}'

    def save(self, *args, **kwargs):
        # Save id_2 on create
        if not self.id_2:
            self.id_2 = secrets_unique_id_2(model_name=self.__class__, length=20)

        super(PartnerDocument, self).save()


class Otp(models.Model):
    code = models.CharField(max_length=20, unique=True)
    data = models.JSONField()
    expiry = models.DateTimeField()

    def save(self, *args, **kwargs):
        # Save code on create
        if not self.code:
            from utils.utils import generate_easy_number

            code = generate_easy_number(8)
            while Otp.objects.filter(code=code).exists():
                # Exists. Create another one
                code = generate_easy_number(8)

            self.code = code

        super(Otp, self).save()

    def __str__(self):
        return f'Otp {self.pk}'


class WalletActivity(models.Model):
    user = models.ForeignKey(User, on_delete=models.CASCADE)
    amount = models.DecimalField(max_digits=13, decimal_places=2)
    event = models.JSONField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name_plural = 'Wallet activities'

    def __str__(self):
        return 'Wallet activity - {}'.format(self.pk)

    def get_abs_amount(self):
        return abs(self.amount)


class LoanRequest(models.Model):
    user = models.ForeignKey(User, on_delete=models.CASCADE)
    amount = models.DecimalField(max_digits=13, decimal_places=2)
    event = models.JSONField()
    created_at = models.DateTimeField(auto_now_add=True)


class PartnerLocation(models.Model):
    partner = models.ForeignKey(Partner, on_delete=models.CASCADE)
    latitude = models.DecimalField(max_digits=10, decimal_places=7)
    longitude = models.DecimalField(max_digits=10, decimal_places=7)
    timestamp = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-timestamp']

    def __str__(self):
        return f'Location for {self.partner.user.email} at {self.timestamp}'