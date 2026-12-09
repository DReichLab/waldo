from django.db import models
from django.db import transaction
from django.utils import timezone
from datetime import date

from django.contrib.auth.models import User

from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.utils.translation import gettext_lazy as _

from django.db.models import Max, Min, Count, Q, Sum, Exists, OuterRef
from django.db.models.signals import pre_delete
from django.dispatch import receiver

from django.db.models import CharField
from django.db.models.functions import Length
CharField.register_lookup(Length, 'length')

from .layout import PLATE_ROWS, PLATE_WELL_COUNT, PLATE_WELL_COUNT_HALF, validate_row_letter, plate_location, reverse_plate_location_coordinate, reverse_plate_location, duplicate_positions_check_db, p7_qbarcode_source, barcodes_for_location, indices_for_location, rotate_plate, validate_single_occupancy_layout
from .sample_photos import num_sample_photos
from .spreadsheet import *
from .validation import *

import decimal
import re, string
import uuid
from unidecode import unidecode

REICH_LAB = 'Reich Lab'

# we expect a sample number to start with 'S'
# S1234a
# control string will be blank (not NULL/None) for real samples
sample_re = r'S(?P<sample>[\d]+)(?P<control>[a-z]{0,2})'
sample_re_compiled = re.compile(sample_re)
lysate_re = r'(?:\.Y(?P<lysate>[\d]+))?'
extract_re = r'(?:\.E(?P<extract>[\d]+))?'
library_re = r'(?:\.L(?P<library>[\d]+))'
compiled_library_re = re.compile(sample_re + lysate_re + extract_re + library_re)
SID_IID_REGEX = re.compile(r'[SI]?(?P<sample>\d{4,})')

def parse_sample_string(s, full=True):
	if full:
		match = re.fullmatch(sample_re_compiled, s)
	else:
		match = re.match(sample_re_compiled, s)
	if match:
		sample_number = int(match.group(1))
		control = match.group(2)
		return sample_number, control
	else:
		raise ValueError('Error parsing sample {}'.format(s))

def parse_library_id(s):
	match = re.match(compiled_library_re, s)
	if match:
		groupdict = match.groupdict()
		for key, value in groupdict.items():
			if key != 'control' and value is not None:
				groupdict[key] = int(value)
		return groupdict
	else:
		raise ValueError('Error parsing library_id {}'.format(s))


def get_value(obj, *property_name_chain, default=''):
	current_object = obj
	for property_name in property_name_chain:
		if current_object is None:
			return default
		current_object = getattr(current_object, property_name)
		# resolve functions to objects to enable using methods in chain
		if callable(current_object):
			current_object = current_object()
	return current_object

# convert a non-empty string using a conversion function
# or return None
def value_convert_or_none(value_str, conversion_function):
	trimmed_value_str = value_str.strip()
	if len(trimmed_value_str) > 0:
		return conversion_function(trimmed_value_str)
	return None
	
# For FluidX, convert strings that look like NO READ to None
REGEX_NO_READ = re.compile(r'(?i)NO[\s]*READ')
def fluidx_noread_filter(s):
	# we do not expect "no read" to appear in any real FluidX barcode
	if s is None or len(s) == 0 or re.search(REGEX_NO_READ, s):
		return None
	else:
		return s
		
class Timestamped(models.Model):
	creation_timestamp = models.DateTimeField(default=timezone.now, null=True)
	created_by = models.CharField(max_length=20, blank=True)
	modification_timestamp = models.DateTimeField(default=timezone.now, null=True)
	modified_by = models.CharField(max_length=20, blank=True)
	
	class Meta:
		abstract = True
	
	# save_user is a Django User object
	def save(self, *args, **kwargs):
		if 'save_user' in kwargs:
			save_user = kwargs.pop('save_user')
		else:
			save_user = getattr(self, 'save_user', None)
		current_time = timezone.now()
		if save_user is not None:
			self.modified_by = save_user.username
			if self.pk is None:
				self.created_by = save_user.username
		if self.pk is None:
			self.creation_timestamp = current_time
		self.modification_timestamp = current_time
		super(Timestamped, self).save(*args, **kwargs)
		
class TimestampedWellPosition(Timestamped):
	row = models.CharField(max_length=1, validators=[validate_row_letter], null=True)
	column = models.PositiveSmallIntegerField(validators=[MinValueValidator(1), MaxValueValidator(12)], null=True)
	
	class Meta:
		abstract = True
		
	def same_position(self, other_position):
		return self.row == other_position.row and self.column == other_position.column
	
	# This intentionally does not save the model so we can apply it to a temporary instance in memory
	def set_position(self, position_string):
		if len(position_string) > 0:
			self.row = position_string[0]
			self.column = int(position_string[1:])
		else:
			self.row = None
			self.column = None
	
	def __str__(self):
		row_str = f'{self.row}' if self.row else ''
		column_str =  f'{self.column}' if self.column else ''
		return f'{row_str}{column_str}'
		
	def clean(self):
		super(TimestampedWellPosition, self).clean()
		has_row = self.row is not None
		has_column = self.column is not None
		if (has_row and not has_column) or (not has_row and has_column):
			raise ValidationError(_('well positions cannot have only one of row and column specified')) 
	
	# rotate the plate by 180 degrees
	def rotate(self):
		row_index = PLATE_ROWS.index(self.row)
		self.column = (12 + 1) - self.column
		self.row = PLATE_ROWS[len(PLATE_ROWS) - row_index - 1]

class Shipment(Timestamped):
	shipment_name = models.CharField(max_length=30, db_index=True, unique=True)
	arrival_date = models.DateField(null=True)
	arrival_method = models.CharField(max_length=255, blank=True)
	tracking_number = models.CharField(max_length=30, blank=True)
	arrival_notes = models.TextField(blank=True)
	shipment_notes = models.TextField(blank=True)
	documents_location = models.TextField(blank=True)
	additional_information_location = models.TextField(blank=True)
	
class Collaborator(Timestamped):
	first_name = models.CharField(max_length=50, db_index=True)
	last_name = models.CharField(max_length=50, db_index=True)
	title = models.CharField(max_length=65, help_text="Collaborator's professional title", blank=True)
	institution = models.CharField(max_length=100, db_index=True, help_text="Collaborator's associated institution or company", blank=True)
	department = models.CharField(max_length=110, help_text="Collaborator's department or division", blank=True)
	address_1 = models.CharField(max_length=70, blank=True)
	address_2 = models.CharField(max_length=50, blank=True)
	address_3 = models.CharField(max_length=50, blank=True)
	city = models.CharField(max_length=50, blank=True)
	county_region = models.CharField(max_length=50, blank=True)
	state = models.CharField(max_length=50, blank=True)
	country = models.CharField(max_length=50, db_index=True, blank=True)
	postal_code = models.CharField(max_length=20, blank=True)
	phone_number_office = models.CharField(max_length=30, blank=True)
	phone_number_mobile = models.CharField(max_length=30, blank=True)
	email_1 = models.CharField(max_length=50, blank=True)
	email_2 = models.CharField(max_length=50, blank=True)
	skype_user_name = models.CharField(max_length=30, blank=True)
	facetime_user_name = models.CharField(max_length=30, blank=True)
	whatsapp_user_name = models.CharField(max_length=30, blank=True)
	twitter = models.CharField(max_length=50, blank=True)
	facebook = models.CharField(max_length=50, blank=True)
	website = models.CharField(max_length=200, blank=True)
	research_gate_academia = models.CharField(max_length=100, blank=True)
	notes = models.TextField(help_text='Additional information about collaborator', blank=True)
	is_institution = models.BooleanField(default=False, help_text='Is an institution and not a person')
	
	primary_collaborator = models.BooleanField(null=True, db_index=True, help_text='Is this person a Primary Collaborator? This field is used select collaborators for Harvard office of Academic Reasearch Integrity approval')
	ora_approval = models.BooleanField(db_index=True, help_text='Has the Harvard office of Academic Research Integrity cleared this collaborator?', default=False)
	
	def name(self):
		if self.is_institution:
			return self.institution
		return f'{self.first_name} {self.last_name}'
	
	def get_name_last_first(self):
		if self.is_institution:
			return self.institution
		return f'{self.last_name}, {self.first_name}'
		
	def __str__(self):
		return self.name()

class PublicationType(models.Model):
	category = models.CharField(max_length=50, blank=False, help_text='For example, genetic or archaeological')
	
	def __str__(self):
		return self.category
	
class Publication(Timestamped):
	abbreviation = models.TextField(unique=True, help_text='Unique identifier for paper')
	title = models.CharField(max_length=200)
	first_author = models.CharField(max_length=50, blank=True)
	year = models.PositiveSmallIntegerField(null=True)
	journal = models.CharField(max_length=100, blank=True)
	pages = models.CharField(max_length=30, blank=True)
	author_list = models.TextField(blank=True)
	url = models.CharField(max_length=50, blank=True)
	publication_type = models.ForeignKey(PublicationType, on_delete=models.PROTECT, null=True)
	notes = models.TextField(blank=True)
	is_draft = models.BooleanField(default=False, help_text='Drafts do not mark genetic analysis entries as published. This should be false for any published paper. ')

class WetLabStaff(Timestamped):
	first_name = models.CharField(max_length=30, db_index=True)
	last_name = models.CharField(max_length=30, db_index=True)
	start_date = models.DateField(null=True)
	end_date = models.DateField(null=True)
	title = models.CharField(max_length=50, blank=True)
	email_1 = models.CharField(max_length=50, blank=True)
	email_2 = models.CharField(max_length=50, blank=True)
	phone_number = models.CharField(max_length=30, blank=True)
	
	login_user = models.ForeignKey(User, on_delete=models.SET_NULL, null=True)
	
	def initials(self):
		return self.first_name[0] + self.last_name[0]
	
	def name(self):
		return f'{self.first_name} {self.last_name}'

def get_wetlab_staff(name):
	if type(name) == list: # change a list to a string
		name = ' '.join(name)
	names = re.split(r'\W+', name)
	error = None
	for name in names:
		try:
			return WetLabStaff.objects.get(Q(first_name__iexact=name) | Q(last_name__iexact=name) | Q(login_user__username__exact=name))
		except (WetLabStaff.DoesNotExist, WetLabStaff.MultipleObjectsReturned) as e:
			error = e
	if len(names) == 2:
		return WetLabStaff.objects.get(first_name__iexact=names[0], last_name__iexact=name)
	if error is not None:
		raise error
	raise WetLabStaff.DoesNotExist
	
def is_active_wetlab(user):
	if not (user.is_active and user.is_authenticated):
		return False
	try:
		wetlab = WetLabStaff.objects.get(login_user=user)
		return True
	except WetLabStaff.DoesNotExist:
		return False
	
class SupportStaff(Timestamped):
	first_name = models.CharField(max_length=30, db_index=True)
	last_name = models.CharField(max_length=30, db_index=True)
	start_date = models.DateField(null=True)
	end_date = models.DateField(null=True)
	title = models.CharField(max_length=50, blank=True)
	email_1 = models.CharField(max_length=50, blank=True)
	email_2 = models.CharField(max_length=50, blank=True)
	phone_number = models.CharField(max_length=30, blank=True)
	
class Return(Timestamped):
	collaborator = models.ForeignKey(Collaborator, on_delete=models.PROTECT)
	return_date = models.DateField(default=date.today)
	return_method = models.CharField(max_length=50, blank=True)
	tracking_number = models.CharField(max_length=30, blank=True)
	courier_delivery_date = models.DateField(null=True)
	return_notes = models.TextField(blank=True)
	
class Country(Timestamped):
	country_name = models.CharField(max_length=100, blank=True)
	region = models.CharField(max_length=100, blank=True)
	subregion = models.CharField(max_length=100, blank=True)
	intermediate_region = models.CharField(max_length=100, blank=True)
	m49_code = models.PositiveSmallIntegerField(null=True)
	iso_alpha2_code = models.CharField(max_length=2, blank=True)
	iso_alpha3_code = models.CharField(max_length=3, blank=True)
	
	def __str__(self):
		return self.country_name

CE_DATE_HELP = 'Positive is year in CE. Negative is year BCE.'

class LocationLevelType(models.Model):
	name = models.TextField(blank=False, unique=True)
	is_suffix = models.BooleanField(default=True)
	
	def __str__(self):
		return self.name

class Location(Timestamped):
	country = models.ForeignKey(Country, on_delete=models.PROTECT, null=True)
	level_1 = models.CharField(max_length=100, blank=True) # coarsest
	level_2 = models.CharField(max_length=100, blank=True)
	level_3 = models.CharField(max_length=100, blank=True)
	level_4 = models.CharField(max_length=100, blank=True)
	level_5 = models.CharField(max_length=100, blank=True) # finest
	# levels do not need reverse accessors
	level_1_type = models.ForeignKey(LocationLevelType, null=True, on_delete=models.PROTECT, related_name='+')
	level_2_type = models.ForeignKey(LocationLevelType, null=True, on_delete=models.PROTECT, related_name='+')
	level_3_type = models.ForeignKey(LocationLevelType, null=True, on_delete=models.PROTECT, related_name='+')
	level_4_type = models.ForeignKey(LocationLevelType, null=True, on_delete=models.PROTECT, related_name='+')
	level_5_type = models.ForeignKey(LocationLevelType, null=True, on_delete=models.PROTECT, related_name='+')
	site = models.TextField(blank=True)
	description = models.TextField(blank=True)
	latitude = models.CharField(max_length=20, blank=True) # TODO convert to spatial
	longitude = models.CharField(max_length=20, blank=True) # TODO
	ecological_zone = models.CharField(max_length=50, blank=True)
	river_basin = models.CharField(max_length=50, blank=True)
	mountain = models.CharField(max_length=50, blank=True)
	
	class Meta:
		unique_together = ['site', 'country']
	
	def __str__(self):
		return self.site
	
	def locality_str(self):
		levels = []
		for level, level_type in zip([self.level_1, self.level_2, self.level_3, self.level_4, self.level_5], [self.level_1_type, self.level_2_type, self.level_3_type, self.level_4_type, self.level_5_type]):
			if len(level) > 0:
				level_string = level
				if level_type:
					if level_type.is_suffix:
						level_string += ' ' + level_type.name
					else:
						level_string = level_type.name + ' ' + level
				levels += [level_string]
		s = self.site
		if len(levels) > 0:
			s += f' ({", ".join(levels)})'
		return s
		
	def get_absolute_url(self):
		from django.urls import reverse
		
		return reverse("sample_archaeology_site_edit", kwargs={"site_pk": self.pk})
	
# for periods and cultures
# return date BP (1950) and date interval in CE
def date_range_elements(d):
	def date_plus_era_label(x):
		return f'{abs(x)} {"CE" if x >= 0 else "BCE"}'
	
	if d.date_start and d.date_end:
		date_center = int((d.date_start + d.date_end) / 2)
		date_bp = 1950 - date_center
		label_start = ''
		if d.date_end > 0:
			label_end = 'CE'
			if d.date_start <= 0:
				label_start = 'BCE '
		else:
			label_end = 'BCE'
			
		date_range_string = f'{abs(d.date_start)} {label_start}- {abs(d.date_end)} {label_end}'
	else:
		date_bp = ''
		date_range_string = ''
	
	return date_bp, date_range_string
	
class Period(Timestamped):
	abbreviation = models.CharField(max_length=50, unique=True)
	text = models.TextField(blank=True)
	region = models.CharField(max_length=50, blank=True)
	description = models.TextField(blank=True)
	date_range = models.CharField(max_length=50, blank=True)
	date_start = models.IntegerField(null=True, help_text=CE_DATE_HELP)
	date_end = models.IntegerField(null=True, help_text=CE_DATE_HELP)
	date_accuracy = models.FloatField(null=True)
	ancient_region = models.BooleanField(default=False, help_text='Ancient regions head the group label period section')
	
	def __str__(self):
		return self.abbreviation
	
class Culture(Timestamped):
	abbreviation = models.CharField(max_length=50, unique=True)
	text = models.TextField(blank=True)
	region = models.CharField(max_length=50, blank=True)
	description = models.TextField(blank=True)
	date_range = models.CharField(max_length=50, blank=True)
	date_start = models.IntegerField(null=True, help_text=CE_DATE_HELP)
	date_end = models.IntegerField(null=True, help_text=CE_DATE_HELP)
	date_accuracy = models.FloatField(null=True)
	super_culture = models.ForeignKey('self', on_delete=models.PROTECT, null=True, help_text='')
	
	def __str__(self):
		return self.abbreviation
	
class Storage(Timestamped):
	equipment_type = models.CharField(max_length=50, blank=True)
	equipment_location = models.CharField(max_length=50, blank=True)
	equipment_name = models.CharField(max_length=50, blank=True)
	shelf = models.PositiveSmallIntegerField(null=True)
	rack = models.PositiveSmallIntegerField(null=True)
	drawer = models.PositiveSmallIntegerField(null=True)
	unit_name = models.CharField(max_length=50, blank=True)
	unit_type = models.CharField(max_length=50, blank=True)
	
# Samples are sequenced in batches with similar expected complexity to prevent more complex samples from overwhelming less complex samples
class ExpectedComplexity(models.Model):
	description = models.CharField(max_length=50, unique=True)
	sort_order = models.SmallIntegerField()

single_controls = []
a_controls = []
b_controls = []
c_controls = []
for c in string.ascii_lowercase:
	single_controls += [c]
	a_controls += [f'a{c}']
	b_controls += [f'b{c}']
	c_controls += [f'c{c}']
CONTROL_CHARACTERS = single_controls + a_controls + b_controls + c_controls

class SkeletalElementCategory(models.Model):
	category = models.CharField(max_length=50, blank=True)
	sort_order = models.PositiveSmallIntegerField(default=1, help_text='For changing display order of categories in web interface')

class ArchaeologicalAssemblageType(models.Model):
	name = models.CharField(max_length=50, blank=False, unique=True, help_text='Category for archaeological assemblage')

class ArchaeologicalAssemblage(Timestamped):
	burial_code = models.TextField(blank=False)
	category = models.ForeignKey(ArchaeologicalAssemblageType, on_delete=models.PROTECT, null=True) # TODO should be non-null, but needs to support null as types are not initially known
	site = models.ForeignKey(Location, on_delete=models.PROTECT, null=True)
	date_start = models.IntegerField(null=True, help_text='Date from Archaeologist. ' + CE_DATE_HELP)
	date_end = models.IntegerField(null=True, help_text='Date from Archaeologist. ' + CE_DATE_HELP)
	date_notes = models.TextField(blank=True)
	resolved_date_start = models.IntegerField(null=True, help_text=CE_DATE_HELP)
	resolved_date_end = models.IntegerField(null=True, help_text=CE_DATE_HELP)
	date_accuracy = models.FloatField(null=True)

# For old samples without active genetic ids, we still support samples, so they can be listed as published without needing to recreate the genetic analysis
class PublicationLabels(Timestamped):
	sample = models.ForeignKey('Sample', on_delete=models.PROTECT)
	publication = models.ForeignKey(Publication, on_delete=models.PROTECT)
	individual_id = models.CharField(max_length=50, blank=True, help_text='Individual ID in paper')
	group_label = models.CharField(max_length=200, blank=True, help_text='Group label for sample in paper')
	digital_accession_number = models.CharField(max_length=100, blank=True, help_text='Reference to access published data')
	genetic_id = models.TextField(blank=True, help_text='Genetic ID identifying published analysis. Needed if there is more than one anno file line for this individual.')
	genetic_id_entry = models.ForeignKey('sequencing_run.GeneticAnalysis', null=True, on_delete=models.PROTECT, help_text='Analysis that was published. This should replace the sample and text genetic ID.')
	published_data = models.ForeignKey('DataInstance', on_delete=models.PROTECT, null=True, help_text='Published data. ')
	meta_data_published = models.BooleanField(default=True, help_text='Generally samples have meta data published with data. However, there are examples of samples having genetic data published without their metadata, usually with the intention that the metadata will be appear in a later publication.')
	
	def clean(self):
		super(PublicationLabels, self).clean()
		# make sure sample is consistent
		if self.sample and self.genetic_id_entry and self.sample != self.genetic_id_entry.data_instance.primary_sample:
			raise ValidationError(_(f'sample is inconsistent: {str(self.sample)} {str(self.genetic_id_entry.data_instance.primary_sample)}'))
		if len(self.genetic_id) > 0 and self.genetic_id_entry is not None and self.genetic_id != self.genetic_id_entry.genetic_id:
			raise ValidationError(_(f'genetic_id is inconsistent: {self.genetic_id} {self.genetic_id_entry.genetic_id}'))
	
class SampleDate():
	def __init__(self, source, label, date_bp, date_stdev=None, date_range=None):
		self.source = source
		self.label = label
		self.date_bp = date_bp
		self.date_stdev = date_stdev
		self.date_range = date_range
		
class SpecialRestriction(models.Model):
	anno_file_key = models.PositiveSmallIntegerField(unique=True, db_index=True)
	description = models.TextField(blank=False, unique=True)
	
	def __str__(self):
		return str(self.anno_file_key)

class Sample(Timestamped):
	reich_lab_id = models.PositiveIntegerField(db_index=True, null=True, help_text=' assigned when a sample is selected from the queue by the wetlab')
	external_id = models.CharField(max_length=30, null=True, blank=True, unique=True, db_index=True, help_text='identifier assigned externally')
	control = models.CharField(max_length=2, blank=True, help_text='Non-empty value indicates this is a control')
	queue_id = models.PositiveIntegerField(db_index=True, unique=True, null=True)
	
	collaborator = models.ForeignKey(Collaborator, on_delete=models.PROTECT, null=True) # sample provider
	secondary_collaborators = models.ManyToManyField(Collaborator, related_name='secondary_collaborators')
	collection_keeper = models.ForeignKey(Collaborator, on_delete=models.PROTECT, null=True, related_name='collection_keeper')
	excavator = models.ForeignKey(Collaborator, on_delete=models.PROTECT, null=True, related_name='excavator')

	shipment = models.ForeignKey(Shipment, on_delete=models.PROTECT, null=True)
	return_id = models.ForeignKey(Return, on_delete=models.PROTECT, null=True)
	
	periods = models.ManyToManyField(Period)
	cultures = models.ManyToManyField(Culture)
	publications = models.ManyToManyField(Publication, through='PublicationLabels', related_name='published_id_and_group_label')

	individual_id = models.CharField(max_length=15, blank=True, db_index=True)
	primary_sample = models.ForeignKey('Sample', null=True, on_delete=models.PROTECT, help_text='Primary sample entry for data. Use for duplicates.')
	
	skeletal_element = models.CharField(max_length=50, blank=True, help_text='Type of bone sample submitted for aDNA analysis')
	skeletal_element_category = models.ForeignKey(SkeletalElementCategory, null=True, on_delete=models.PROTECT)
	skeletal_code = models.CharField(max_length=150, blank=True, help_text='Sample identification code assigned by the Reich Lab')
	collaborator_code = models.TextField(blank=True, help_text='Sample identification code assigned by the collaborator')
	archaeological_assemblage = models.ForeignKey(ArchaeologicalAssemblage, on_delete=models.PROTECT, null=True)
	burial_subcode = models.CharField(max_length=50, blank=True, help_text='For differentiating separate individuals in the same burial/archaeological assemblage')
	excavation_year = models.PositiveSmallIntegerField(null=True, help_text='The year this sample was excavated.')
	excavation_grid = models.TextField(blank=True, help_text='Sector unit and depth describing the particular part of the excavation area where this sample was found.')
	sample_date = models.TextField(blank=True, help_text='Age of sample; either a radiocarbon date or a date interval.')
	date_start = models.IntegerField(null=True, help_text=CE_DATE_HELP)
	date_end = models.IntegerField(null=True, help_text=CE_DATE_HELP)
	average_bp_date = models.FloatField(null=True, help_text='Average Before Present date, calculated from average of calibrated date range after conversion to BP dates')
	date_stdev = models.DecimalField(max_digits=8, decimal_places=1, null=True)
	date_fix_flag = models.TextField(help_text='Flag for any issues with the date information submitted by the collaborator', blank=True)
	group_label = models.CharField(max_length=100, blank=True, help_text='Country_Culture_Period of Individual')
	outlier = models.CharField(max_length=50, blank=True, help_text='Outlier designation component of group label of an Individual')
	notes = models.TextField(blank=True, help_text='technician notes')
	notes_2 = models.TextField(blank=True, help_text='Any notes from the collaborator about the individual, sample, site, etc.')
	collaborators = models.TextField(max_length=300, blank=True, help_text='List of additional collaborators asociated with the sample or reference if sample has been published') # convert to many-to-many field
	morphological_sex = models.CharField(max_length=20, blank=True, help_text='Sex as determined by skeletal remains') # TODO enumerated? 
	morphological_age = models.CharField(max_length=25, blank=True, help_text='Age as determined by skeletal remains: adult, child, infant, etc.') # TODO enumerated?
	morphological_age_range = models.CharField(max_length=15, blank=True, help_text='Age range in years as determined by skeletal remains') # TODO map to interval 
	loan_expiration_date = models.DateField(null=True, help_text='Date by which samples need to be returned to collaborator')
	dating_status = models.TextField(blank=True, help_text="David Reich's radiocarbon dating status as noted in his anno file") # TODO enumerate?
	
	accession_number = models.TextField(blank=True)
	pathology = models.TextField(blank=True)
	
	expected_complexity = models.ForeignKey(ExpectedComplexity, on_delete=models.SET_NULL, null=True)
	approved_negative_results = models.BooleanField(default=False, help_text='Approved for full reporting of negative results and photographs')
	approved_photo_sharing = models.BooleanField(null=True, help_text='Approved for sharing sample photographs. Null indicates unknown.')
	special_restrictions = models.BooleanField(null=True, default=False, help_text='There are special restrictions on the use of this sample.')
	special_restriction = models.ForeignKey(SpecialRestriction, on_delete=models.PROTECT, null=True)
	
	group_label_use_country = models.BooleanField(default=True)
	group_label_use_level_1 = models.BooleanField(default=False)
	group_label_use_level_2 = models.BooleanField(default=False)
	group_label_use_site = models.BooleanField(default=True)
	group_label_use_period = models.BooleanField(default=True)
	group_label_use_culture = models.BooleanField(default=True)
	
	class Meta:
		unique_together = ['reich_lab_id', 'control']
		
	def assign_reich_lab_sample_number(self, **kwargs):
		if self.reich_lab_id is None:
			max_sample_number = Sample.objects.all().aggregate(Max('reich_lab_id'))['reich_lab_id__max']
			next_sample_number = max_sample_number + 1
			self.reich_lab_id = next_sample_number
			self.individual_id = f'I{self.reich_lab_id:04d}'
			self.save(**kwargs)
		return self.reich_lab_id
	
	def is_control(self):
		return len(self.control) > 0
	
	def __str__(self):
		if self.reich_lab_id:
			return f'S{self.reich_lab_id:04d}{self.control}'
		elif self.external_id:
			return self.external_id
		else:
			return str(self.id)
		
	def num_existing_photos(self):
		if self.reich_lab_id:
			return num_sample_photos(self.reich_lab_id)
		else:
			return 0
			
	def get_site(self):
		return get_value(self.archaeological_assemblage, 'site', default=None)
			
	def get_country(self):
		return get_value(self.archaeological_assemblage, 'site', 'country', default=None)
			
	def location_str(self):
		return get_value(self, 'get_site', 'locality_str')
		
	def get_periods_str(self, short=False):
		if len(self.periods.all()) > 0:
			periods = self.periods.filter(abbreviation__length__gt=0).order_by('-ancient_region', 'date_start')
			if short:
				return '_'.join([period.abbreviation for period in periods])
			else:
				return ', '.join([period.text for period in periods])
		return ''
	
	def get_cultures_str(self, short=False):
		if len(self.cultures.all()) > 0:
			cultures = self.cultures.filter(abbreviation__length__gt=0).order_by('date_start')
			if short:
				return '_'.join([culture.abbreviation for culture in cultures])
			else:
				return ', '.join([culture.text for culture in cultures])
		return ''
			
			
	# 1. Used to generate extract object for an external sample received as an extract.
	# 2. Used for library negative controls starting at the library batch step. 
	# Any sample should only have one of these. Additional extracts will be recognized as duplicate after genotyping. 
	def originating_extract(self, extraction_lab):
		self.assign_reich_lab_sample_number()
		try:
			extract = Extract.objects.get(sample=self)
		except Extract.DoesNotExist: # 
			extract_id = f'{str(self)}.E1'
			extract = Extract.objects.create(extract_id=extract_id,
					reich_lab_extract_number=1,
					sample=self,
					extract_batch=None,
					extraction_lab=extraction_lab)
		return extract

	def highest_lysate(self):
		max_value = Lysate.objects.filter(powder_sample__sample=self).aggregate(Max('reich_lab_lysate_number', default=0))['reich_lab_lysate_number__max']
		if max_value:
			return max_value
		else:
			return 0
			
	# retain only alphanumeric and _ by replacing inverse
	GROUP_LABEL_ANNO_REGEX_INVERSE = re.compile(r'[^\w]+')
	def get_group_label(self):
		# manually set group label overrides automatic generation
		if len(self.group_label) > 0:
			return self.group_label
		parts = []
		if self.group_label_use_country:
			country = self.get_country()
			if country is not None and len(country.country_name) > 0:
				parts += [country.country_name]
		if self.group_label_use_level_1:
			level_1 = get_value(self, 'get_site', 'level_1', default=None)
			if level_1 is not None and len(level_1) > 0:
				parts += [level_1]
		if self.group_label_use_level_2:
			level_2 = get_value(self, 'get_site', 'level_2', default=None)
			if level_2 is not None and len(level_2) > 0:
				parts += [level_2]
		if self.group_label_use_site:
			site = get_value(self, 'get_site', 'site', default=None)
			if site is not None and len(site) > 0:
				parts += [site]
		if self.group_label_use_period:
			period_s = self.get_periods_str(True)
			if len(period_s) > 0:
				parts += [period_s]
		if self.group_label_use_culture:
			culture_s = self.get_cultures_str(True)
			if len(culture_s) > 0:
				parts += [culture_s]
		return re.sub(Sample.GROUP_LABEL_ANNO_REGEX_INVERSE, '', unidecode('_'.join(parts)))
	
	# priority for dates, in descending order
	# radiocarbon dating of sample
	# radiocarbon dating of archaeological_assemblage
	# culture
	# period
	# return a list of SampleDates
	def dates(self):
		date_list = []
		direct_radiocarbon_dates = RadiocarbonDatedSample.objects.filter(sample=self)
		for d in direct_radiocarbon_dates:
			date_list += [SampleDate('direct radiocarbon', d.radiocarbon_shipment.analysis_lab, d.age_14c_bp, d.age_14c_bp_plus_minus)]
		indirect_radiocarbon_dates = RadiocarbonDatedSample.objects.exclude(archaeological_assemblage=None).filter(archaeological_assemblage=self.archaeological_assemblage)
		for d in indirect_radiocarbon_dates:
			date_list += [SampleDate('indirect radiocarbon', d.radiocarbon_shipment.analysis_lab, d.age_14c_bp, d.age_14c_bp_plus_minus)]
		for d in self.periods.all():
			date_bp, date_range = date_range_elements(d)
			date_list += [SampleDate('Period', d.abbreviation, date_bp, '', date_range)]
		for d in self.cultures.all():
			date_bp, date_range = date_range_elements(d)
			date_list += [SampleDate('Culture', d.abbreviation, date_bp, '', date_range)]
		return date_list
		
	def get_individual_id(self):
		if len(self.individual_id) > 0:
			return self.individual_id
		elif self.reich_lab_id:
			return f'I{reich_lab_id}'
		elif self.external_id:
			return self.external_id
		else:
			raise NotImplementedError()
			
	# The proper place to determine how much powder is left is in the sample, not the powder sample
	# This is because the wetlab rolls over each powder sample into the next
	# When a sample is redrilled, it gets a new sample number
	# This prioritizes lysate layout powder accounting values when they exist over lysate values. The lysate value is the fallback. 
	# Extracts do not store powder values directly. Any extracts without a layout cannot account for powder. 
	def powder_produced(self):
		powder_samples = PowderSample.objects.filter(sample=self)
		total_powder = powder_samples.aggregate(Max('total_powder_produced_mg'))['total_powder_produced_mg__max'] if powder_samples.exists() else 0
		return total_powder
	
	def powder_remaining(self):
		total_powder = self.powder_produced()

		lysates_from_layout = LysateBatchLayout.objects.filter(powder_sample__sample=self, powder_used_mg__isnull=False)
		powder_lysate_layout = lysates_from_layout.aggregate(Sum('powder_used_mg'))['powder_used_mg__sum'] if lysates_from_layout.exists() else 0
		# lysates that do not have layout elements yet
		lysates_without_layout = Lysate.objects.filter(powder_sample__sample=self, lysatebatchlayout__isnull=True, powder_used_mg__isnull=False)
		powder_lysate = lysates_without_layout.aggregate(Sum('powder_used_mg'))['powder_used_mg__sum'] if lysates_without_layout.exists() else 0
		
		extracts_from_layout = ExtractionBatchLayout.objects.filter(powder_sample__sample=self, powder_used_mg__isnull=False)
		powder_extract_layout = extracts_from_layout.aggregate(Sum('powder_used_mg'))['powder_used_mg__sum'] if extracts_from_layout.exists() else 0
		
		try:
			return total_powder - (powder_lysate_layout + powder_lysate + powder_extract_layout)
		except:
			return 'Unknown'
		
def get_sample_by_anyid(sample_str):
	match = re.fullmatch(SID_IID_REGEX, sample_str)
	if match:
		return Sample.objects.get(reich_lab_id=int(match.group('sample')), control='')
	else:
		return Sample.objects.get(external_id=sample_str)
		#return Sample.objects.get(Q(external_id=sample_str) | Q(individual_id=sample_str) )
		
class SamplePrepProtocol(Timestamped):
	preparation_method = models.CharField(max_length=50, help_text='Method used to produce bone powder')
	manuscript_summary = models.TextField(blank=True, help_text='Sampling method summary for manuscripts')
	protocol_reference = models.TextField(blank=True, help_text='Protocol citation')
	notes = models.TextField(blank=True, help_text='Notes about the method used to create bone powder')
	
def get_status_string(status_value, STATES):
	for candidate, string in STATES:
		if candidate == status_value:
			return string
	return 'Unknown'
	
class PowderBatch(Timestamped):
	name = models.CharField(max_length=50, unique=True)
	date = models.DateField(null=True, help_text='Date batch was powdered')
	technician = models.CharField(max_length=50, blank=True)
	technician_fk = models.ForeignKey(WetLabStaff, on_delete=models.SET_NULL, null=True)
	notes = models.TextField(blank=True)
	STOP = 1000
	OPEN = 0
	IN_PROGRESS = 100
	READY_FOR_PLATE = 200
	CLOSED = 300
	
	POWDER_BATCH_STATES = (
		(STOP, 'Stop'),
		(OPEN, 'Open'),
		(IN_PROGRESS, 'In Progress'),
		(READY_FOR_PLATE, 'Ready For Plate'),
		(CLOSED, 'Closed')
	)
	status = models.SmallIntegerField(null=True, default = OPEN, choices=POWDER_BATCH_STATES)
	
	# return string representing status. For templates
	def get_status(self):
		return get_status_string(self.status, self.POWDER_BATCH_STATES)
		
	def assign_sample_prep_queue_entries(self, sample_prep_ids, user):
		failed_assignments = {}
		# first clear powder batch
		to_clear = SamplePrepQueue.objects.filter(powder_batch=self).exclude(id__in=sample_prep_ids)
		for sample_prep_entry in to_clear:
			sample_prep_entry.powder_batch = None
			# existing powder sample is destroyed for this sample prep entry
			if sample_prep_entry.powder_sample != None:
				# in models, powder sample is protected if there is a lysate
				# sample prep entry sets reference to null
				sample_prep_entry.powder_sample.delete()
			if sample_prep_entry.prepared_powder != None:
				sample_prep_entry.prepared_powder.delete()
			sample_prep_entry.save(save_user=user)
		# add samples prep queue entries to powder batch
		for sample_prep_entry in SamplePrepQueue.objects.filter(id__in=sample_prep_ids):
			existing_powder_batch = sample_prep_entry.powder_batch
			if existing_powder_batch == None or existing_powder_batch == self:
				sample_prep_entry.powder_batch = self
				sample_prep_entry.save(save_user=user)
				if sample_prep_entry.powder_sample != None:
					powder_sample = sample_prep_entry.powder_sample
					powder_sample.powder_batch = self
					powder_sample.save(save_user=user)
			else: # already assigned elsewhere
				failed_assignments[sample_prep_entry.id] = sample_prep_entry.powder_batch.name
		# assign reich lab sample number
		# Open is the state where samples can be added. If it is not open, then create the powder sample and assign Reich lab sample number
		if self.status not in [self.OPEN, self.STOP]:
			for sample_prep_entry in SamplePrepQueue.objects.filter(powder_batch=self).order_by('id'):
				sample_prep_entry.new_reich_lab_powder_sample(user)
		return failed_assignments
		
	def assign_powder_prep_queue_entries(self, powder_prep_ids, user):
		# remove unassigned entries
		to_clear = PowderPrepQueue.objects.filter(powder_batch=self).exclude(id__in=powder_prep_ids)
		for powder_prep_entry in to_clear:
			if powder_prep_entry.prepared_powder != None:
				powder_prep_entry.prepared_powder.delete()
			powder_prep_entry.powder_batch = None
			powder_prep_entry.save(save_user=user)
		# assign entries
		for powder_prep_entry in PowderPrepQueue.objects.filter(id__in=powder_prep_ids):
			existing_powder_batch = powder_prep_entry.powder_batch
			if existing_powder_batch == None or existing_powder_batch == self:
				powder_prep_entry.powder_batch = self
				powder_prep_entry.save(save_user=user)
		# Open is the state where samples can be added. If it is not open, then create the powder sample and assign Reich lab sample number
		if self.status not in [self.OPEN, self.STOP]:
			for powder_prep_entry in PowderPrepQueue.objects.filter(powder_batch=self).order_by('id'):
				powder_prep_entry.new_reich_lab_powder_sample(user)
	
	# modify powder samples from spreadsheet
	# it would be better to reuse form validation
	def powder_samples_from_spreadsheet(self, spreadsheet_file, user):
		headers, data_rows = spreadsheet_headers_and_data_rows(spreadsheet_file)
		powder_samples = PowderSample.objects.filter(powder_batch=self)
		if headers[0] != 'powder_sample_id-':
			raise ValueError('powder_sample_id is not first')
			
		for line in data_rows:
			fields = re.split('\t', line)
			powder_sample_id = fields[0]
			if len(powder_sample_id) > 0:
				print(powder_sample_id)
				powder_sample = powder_samples.get(powder_sample_id=powder_sample_id)
				powder_sample.from_spreadsheet_row(headers[1:], fields[1:], user)
				
	def powder_samples_from_lysate_layout_spreadsheet(self, spreadsheet_file, user):
		headers, data_rows = spreadsheet_headers_and_data_rows(spreadsheet_file)
		layout_elements = LysateBatchLayout.objects.filter(powder_batch=self)
		if headers[0] != 'lysate_layout_id-':
			raise ValueError('lysate_layout_id- is not first')
			
		for line in data_rows:
			fields = re.split('\t', line)
			lysate_layout_id = fields[0]
			if len(lysate_layout_id) > 0:
				print(lysate_layout_id)
				powder_sample_layout = layout_elements.get(id=lysate_layout_id)
				powder_sample_layout.from_spreadsheet_row_powder(headers[1:], fields[1:], user)
				
	# Return number of lysate batch wells that have powder from this batch. Missing and unassigned powders have a LysateBatchLayout object with null lysate batch and do not count. 
	# If a powder sample appears in 2 wells, this counts as 2. 
	def number_plated_powder_samples(self):
		elements = LysateBatchLayout.objects.filter(powder_batch=self, lysate_batch__isnull=False, is_lost=False, control_type__isnull=True, powder_sample__isnull=False)
		return len(elements)
		
	# return sorted list of powders from their lysate layout elements so that we have access to their powder used amounts
	def lysate_layout_elements(self):
		return LysateBatchLayout.objects.filter(powder_batch=self).order_by('powder_sample__sample__reich_lab_id')
		
	# close status if all powders have been assigned and status is ready to plate
	# ready to plate status if status was closed but not all powders are assigned
	def close_if_finished(self, any_status=False):
		expected_samples_from_bone = SamplePrepQueue.objects.filter(powder_batch=self).count()
		expected_samples_from_powder = PowderPrepQueue.objects.filter(powder_batch=self).count()
		expected = expected_samples_from_bone + expected_samples_from_powder
		
		assigned = self.number_plated_powder_samples()
		if assigned == expected and expected > 0:
			if any_status or self.status == self.READY_FOR_PLATE:
				self.status = self.CLOSED
				self.save()
		elif assigned > expected and expected > 0:
			raise ValueError(f'more powder samples plated than available {assigned} {expected}')
		elif assigned < expected and (self.status == self.CLOSED):
			self.status = self.READY_FOR_PLATE
			self.save()
		return assigned

class PowderSample(Timestamped):
	powder_sample_id = models.CharField(max_length=15, unique=True, null=False, db_index=True)
	sample = models.ForeignKey(Sample, on_delete=models.PROTECT, help_text='Powder was produced from this sample')
	powder_batch = models.ForeignKey(PowderBatch, on_delete=models.CASCADE, help_text='powder belongs to this processing batch', null=True)
	storage = models.ForeignKey(Storage, on_delete=models.PROTECT, null=True)
	
	sampling_tech = models.CharField(max_length=15, blank=True, help_text='Technique used to produce the bone powder')
	sampling_notes = models.TextField(help_text='Notes from technician about sample quality, method used, mg of bone powder produced and storage location', blank=True)
	total_powder_produced_mg = models.FloatField(null=True, help_text='Total milligrams of bone powder produced from the sample')
	powder_for_extract = models.FloatField(default=0, help_text='Milligrams of powder used for extract') # This is stored here temporarily as it is more properly a property of the extract.
	storage_location = models.CharField(max_length=50, blank=True, help_text='Storage location of remaining bone powder')
	sample_prep_lab = models.CharField(max_length=50, blank=True, help_text='Name of lab where bone powder was produced')
	sample_prep_protocol = models.ForeignKey(SamplePrepProtocol, on_delete=models.SET_NULL, null=True)
	
	def is_control(self):
		return self.powder_sample_id.endswith('NP')
		
	@staticmethod
	def spreadsheet_header(cumulative=False):
		headers = ['powder_sample_id-',
			'skeletal_element_category',
			'sampling_notes',
			'total_powder_produced_mg',
			'powder_for_extract',
			'storage_location',
			'sample_prep_lab',
			'sample_prep_protocol',
			'shipment_name-',
			'collaborator_id-',
			'group_label-',
			'notes-',
			'notes2-',
			'location-',
			]
		if cumulative:
			headers += queue_spreadsheet_header()
		return headers
		
	# for wetlab spreadsheet, return array to output as tsv
	# order corresponds to the spreadsheet header
	def to_spreadsheet_row(self, cumulative=False):
		preparation_method = self.sample_prep_protocol.preparation_method if self.sample_prep_protocol else ''
		shipment_name = self.sample.shipment.shipment_name if self.sample.shipment else ''
		values = [self.powder_sample_id,
			get_value(self.sample.skeletal_element_category, 'category'),
			self.sampling_notes,
			self.total_powder_produced_mg,
			self.powder_for_extract,
			self.storage_location,
			self.sample_prep_lab,
			preparation_method,
			shipment_name,
			csv_text_escape(self.sample.skeletal_code),
			self.sample.group_label,
			self.sample.notes,
			self.sample.notes_2,
			self.sample.location_str(),
		]
		if cumulative:
			prep_entry = None
			try:
				prep_entry = SamplePrepQueue.objects.get(sample=self.sample, powder_batch=self.powder_batch)
			except SamplePrepQueue.DoesNotExist:
				try:
					prep_entry = PowderPrepQueue.objects.get(sample=self.sample, powder_batch=self.powder_batch)
				except PowderPrepQueue.DoesNotExist:
					pass
			values += queue_to_spreadsheet_row(prep_entry, self.sample)
		return values
		
	# from wetlab spreadsheet
	def from_spreadsheet_row(self, headers, arg_array, user):
		skeletal_element_category = arg_array[headers.index('skeletal_element_category')]
		if self.sample.skeletal_element_category.category != skeletal_element_category:
			self.sample.skeletal_element_category = SkeletalElementCategory.objects.get(category=skeletal_element_category)
			self.sample.save(save_user=user)
		
		self.sampling_notes = arg_array[headers.index('sampling_notes')]
		self.total_powder_produced_mg = float( arg_array[headers.index('total_powder_produced_mg')])
		self.powder_for_extract = float(arg_array[headers.index('powder_for_extract')])
		self.storage_location = arg_array[headers.index('storage_location')]
		self.sample_prep_lab = arg_array[headers.index('sample_prep_lab')]
		
		preparation_method = arg_array[headers.index('sample_prep_protocol')]
		self.sample_prep_protocol = SamplePrepProtocol.objects.get(preparation_method=preparation_method)
		self.save(save_user=user)

	# return the highest lysate number for this sample
	def highest_lysate(self):
		if self.sample:
			return self.sample.highest_lysate()
		else:
			return 0
			
	def powder_remaining(self):
		lysates = LysateBatchLayout.objects.filter(powder_sample=self, powder_used_mg__isnull=False)
		powder_for_lysates = lysates.aggregate(Sum('powder_used_mg'))['powder_used_mg__sum'] if lysates.exists() else 0.0
		extracts = ExtractionBatchLayout.objects.filter(powder_sample=self, powder_used_mg__isnull=False)
		powder_for_extracts = extracts.aggregate(Sum('powder_used_mg'))['powder_used_mg__sum'] if extracts.exists() else 0.0
		total_powder = self.total_powder_produced_mg if self.total_powder_produced_mg else 0.0
		return total_powder - powder_for_lysates - powder_for_extracts
	
class ExtractionProtocol(Timestamped):
	name = models.CharField(max_length=150)
	start_date = models.DateField(null=True, blank=True)
	end_date = models.DateField(null=True, blank=True)
	description = models.TextField(blank=True)
	manual_robotic = models.CharField(max_length=20, blank=True)
	total_lysis_volume = models.FloatField(null=True, blank=True)
	lysate_fraction_extracted = models.FloatField(null=True, blank=True)
	final_extract_volume = models.FloatField(null=True, blank=True)
	binding_buffer = models.CharField(max_length=20, blank=True)
	manuscript_summary = models.CharField(max_length=150, blank=True)
	protocol_reference = models.TextField(blank=True)
	active = models.BooleanField(default=True)
	
	def lysate_volume_used(self):
		return self.total_lysis_volume * self.lysate_fraction_extracted
	
# enumeration of the control types
class ControlType(models.Model):
	control_type = models.CharField(max_length=25, unique=True)
	
# the set of controls for a plate. Each control has a ControlLayout element containing its plate position.
class ControlSet(Timestamped):
	layout_name = models.CharField(max_length=25, db_index=True, unique=True)
	notes = models.TextField(blank=True)
	active = models.BooleanField(default=True)

# a control layout is applied to batch layouts to add controls
class ControlLayout(TimestampedWellPosition):
	control_set = models.ForeignKey(ControlSet, on_delete=models.CASCADE)
	control_type = models.ForeignKey(ControlType, on_delete=models.PROTECT)
	active = models.BooleanField(default=True)
	notes = models.TextField(blank=True)

EXTRACT_NEGATIVE = 'Extract Negative'
LIBRARY_NEGATIVE = 'Library Negative'
LIBRARY_POSITIVE = 'Library Positive'

EXTRACT_AND_LIBRARY_CONTROLS = [EXTRACT_NEGATIVE, LIBRARY_NEGATIVE, LIBRARY_POSITIVE]

PCR_NEGATIVE = 'PCR Negative'
CAPTURE_POSITIVE = 'Capture Positive'
CAPTURE_POSITIVE_LIBRARY_NAME_DS = 'capture_positive_ds'
OTHER_CONTROL = 'other'

# find the Reich Lab sample number associated with a layout element
# Lookup depends on the type of layout element
# For new style of control naming where we do not assign Reich lab sample numbers, the proper result is None
def control_sample_number_from_layout_element(control_layout_element):
	reich_lab_sample_number = None
	if control_layout_element.control_type is None:
		raise ValueError('Not a control')
	if isinstance(control_layout_element, LysateBatchLayout):
		if control_layout_element.powder_sample and control_layout_element.powder_sample.sample:
			reich_lab_sample_number = control_layout_element.powder_sample.sample.reich_lab_id
	elif isinstance(control_layout_element, ExtractionBatchLayout):
		if control_layout_element.lysate and control_layout_element.lysate.powder_sample and control_layout_element.lysate.powder_sample.sample:
			reich_lab_sample_number = control_layout_element.lysate.powder_sample.sample.reich_lab_id
	elif isinstance(control_layout_element, LibraryBatchLayout):
		sample = get_value(control_layout_element, 'extract', 'get_sample')
		if sample:
			reich_lab_sample_number = sample.reich_lab_id
	else:
		raise ValueError('Unhandled class')
	return reich_lab_sample_number

# extract negative and library negative controls get Reich lab sample numbers
# find the sample number for one of these types from lysate batch layout elements
def control_sample_number(control_element_queryset):
	reich_lab_sample_number = None
	for control_layout_element in control_element_queryset:
		current_sample_number = control_sample_number_from_layout_element(control_layout_element)
		if reich_lab_sample_number is None:
			reich_lab_sample_number = current_sample_number
		elif reich_lab_sample_number != current_sample_number:
			raise ValueError(f'Multiple control sample ids: {reich_lab_sample_number} {current_sample_number}')
	return reich_lab_sample_number
	
# We are discontinuing use of Reich lab sample number assignments for controls. 
# This is the replacement name
# Each control needs a distinct name, so we assign an index based on the number of existing products that exist
def control_name_string(batch_name, control_type, num_existing):
	# remove _LY from batch name, if present
	if batch_name.endswith('_LY') or batch_name.endswith('_RE') or batch_name.endswith('_DS') or batch_name.endswith('_SS'):
		batch_name = batch_name[:-3]
	# lowercase control negative type
	control_type_str = control_type.control_type
	if control_type_str == EXTRACT_NEGATIVE:
		short_control_str = 'extract'
	elif control_type_str == LIBRARY_NEGATIVE:
		short_control_str = 'library'
	else:
		raise ValueError(f'Unhandled control type {control_type_str}')
		
	return f'control_{short_control_str}_{num_existing+1}_{batch_name}'

# map a control_name_string back to a control type
def control_from_name_string(control_name_string_str):
	if control_name_string_str.startswith('control_'):
		parts = control_name_string_str.split('_')
		if parts[1] == 'extract':
			return ControlType.objects.get(control_type=EXTRACT_NEGATIVE)
		elif parts[1] == 'library':
			return ControlType.objects.get(control_type=LIBRARY_NEGATIVE)
	elif control_name_string_str == CAPTURE_POSITIVE_LIBRARY_NAME_DS:
		return ControlType.objects.get(control_type=CAPTURE_POSITIVE)
	elif control_name_string_str == PCR_NEGATIVE:
		return ControlType.objects.get(control_type=PCR_NEGATIVE)
	raise ValueError(f'Unanticipated control name string {control_name_string_str}')

# this creates a lysate for a layout_element if it does not exist, and returns the existing one otherwise
def create_lysate(lysate_layout_element, lysate_batch, user):
	# library positive controls do not generate lysates
	if lysate_layout_element.control_type == ControlType.objects.get(control_type=LIBRARY_POSITIVE):
		return None
	# only create the lysate from powder for this well once
	elif lysate_layout_element.lysate is not None:
		return lysate_layout_element.lysate
	else:
		sample = None
		powder_sample = lysate_layout_element.powder_sample
		next_lysate_number = 1
		# lysate name starting from a sample
		if powder_sample:
			if powder_sample:
				sample = powder_sample.sample
				next_lysate_number = powder_sample.highest_lysate() +1
				prior_id = str(sample)
			else:
				raise ValueError(f'powder sample without sample {powder_sample.powder_sample_id}')
		else: # lysate name for a control
			num_existing_lysates_for_control_type = LysateBatchLayout.objects.filter(lysate_batch=lysate_batch, control_type=lysate_layout_element.control_type, powder_sample=None, lysate__isnull=False).count()
			prior_id = control_name_string(lysate_batch.batch_name, lysate_layout_element.control_type, num_existing_lysates_for_control_type)
			lysate_id = ''
		lysate_id = f'{prior_id}.Y{next_lysate_number}'
		print(f'created lysate id {lysate_id} {lysate_layout_element}')
		# library negatives have no lysis volume
		is_library_negative = (lysate_layout_element.control_type is not None) and (lysate_layout_element.control_type.control_type == LIBRARY_NEGATIVE)
		total_volume_produced = lysate_batch.protocol.total_lysis_volume if not is_library_negative else 0
		powder_used_mg = get_value(lysate_layout_element, 'powder_used_mg', default=0)
		lysate = Lysate(lysate_id=lysate_id,
					reich_lab_lysate_number=next_lysate_number,
					powder_sample=powder_sample,
					sample=sample,
					lysate_batch=lysate_batch,
					powder_used_mg=powder_used_mg,
					total_volume_produced=total_volume_produced)
		lysate.save(save_user=user)
		lysate_layout_element.lysate = lysate
		lysate_layout_element.save(save_user=user)
		
		return lysate
		
# reused at least for LysateBatch and ExtractionBatch
# find sample numbers used for existing controls
# remove all controls (in preparation for readding with new layout)
# existing_controls is a queryset of layout for a batch
def existing_controls_cleanup(existing_controls, user):
	# we check the existing controls for sample ids
	# Extract Negative: find the Reich lab sample ID used for extract negatives for this extract batch
	extract_negative_controls = existing_controls.filter(control_type__control_type=EXTRACT_NEGATIVE)
	extract_negative_sample_id = control_sample_number(extract_negative_controls)
	# Library Negative: find the Reich lab sample ID used for library negatives for this extract batch
	library_negative_controls = existing_controls.filter(control_type__control_type=LIBRARY_NEGATIVE)
	library_negative_sample_id = control_sample_number(library_negative_controls)
	
	# remove existing control layout entries
	for existing_control in existing_controls:
		existing_control.destroy_control(user)
		existing_control.delete()
	
	return extract_negative_sample_id, library_negative_sample_id

# turn powders into lysates
class LysateBatch(Timestamped):
	batch_name = models.CharField(max_length=50, unique=True, help_text='Usually ends with _LY')
	protocol = models.ForeignKey(ExtractionProtocol, on_delete=models.PROTECT, null=True)
	technician = models.CharField(max_length=50, blank=True)
	technician_fk = models.ForeignKey(WetLabStaff, on_delete=models.SET_NULL, null=True)
	date = models.DateField(null=True)
	robot = models.CharField(max_length=20, blank=True)
	note = models.TextField(blank=True)
	layout = models.ManyToManyField(PowderSample, through='LysateBatchLayout', related_name='powder_sample_assignment')
	control_set = models.ForeignKey(ControlSet, on_delete=models.SET_NULL, null=True)
	
	OPEN = 0
	IN_PROGRESS = 100
	CLOSED = 200
	STOP = 1000
	
	LYSATE_BATCH_STATES = (
		(OPEN, 'Open'),
		(IN_PROGRESS, 'In progress'),
		(CLOSED, 'Closed'),
		(STOP, 'Stop')
	)
	status = models.PositiveSmallIntegerField(default = OPEN, choices=LYSATE_BATCH_STATES)
	freezer_date = models.DateField(null=True)

	def clean(self):
		super(LysateBatch, self).clean()
		for lysate in Lysate.objects.filter(lysate_batch=self):
			lysate.clean()
		layout_elements = self.layout_elements()
		for layout_element in layout_elements:
			layout_element.clean()
		if self.status == self.CLOSED:
			validate_single_occupancy_layout(layout_elements)

	# convenience
	def layout_elements(self):
		return LysateBatchLayout.objects.filter(lysate_batch=self).exclude(lysate_batch=None).order_by('column', 'row', 'lysate__sample__reich_lab_id')
	
	# return string representing status. For templates
	def get_status(self):
		for state_int, state_name in self.LYSATE_BATCH_STATES:
			if state_int == self.status:
				return state_name
		raise ValueError(f'No lysate batch status {self.status}')
		
	# retain only powder samples in layout_element_ids
	# in addition, preserve controls
	# update status for affected powder batches
	def restrict_layout_elements(self, layout_element_ids, user):
		to_remove = LysateBatchLayout.objects.filter(lysate_batch=self).exclude(id__in=layout_element_ids).exclude(control_type__isnull=False)
		for layout_element in to_remove:
			layout_element.lysate_batch = None
			layout_element.save(save_user=user)
		
		powder_batch_ids = [x.powder_sample.powder_batch.id for x in to_remove]
		for powder_batch in PowderBatch.objects.filter(id__in=powder_batch_ids):
			powder_batch.close_if_finished()
	
	# assign LysateBatchLayout elements
	def assign_powder_samples(self, layout_element_ids, user):
		print(f'assign_powder_samples layout_element_ids {layout_element_ids}')

		powder_batch_ids = [] # to update powder batch status
		for lysate_batch_layout in LysateBatchLayout.objects.filter(id__in=layout_element_ids):
			lysate_batch_layout.lysate_batch = self
			# well positions are left as they are, including NULL, until layout assigns them
			lysate_batch_layout.save(save_user = user)
			
			if lysate_batch_layout.powder_sample.powder_batch not in powder_batch_ids:
				powder_batch_ids.append(lysate_batch_layout.powder_sample.powder_batch.id)
			
		# update status of powder batches for new samples
		for powder_batch in PowderBatch.objects.filter(id__in=powder_batch_ids):
			powder_batch.close_if_finished()
			
	def num_controls(self):
		existing_controls = LysateBatchLayout.objects.filter(lysate_batch=self, control_type__isnull=False)
		return existing_controls.count()
	
	def has_lysates(self):
		return LysateBatchLayout.objects.filter(lysate_batch=self, lysate__isnull=False).exists()
	
	# assign a layout, one powder sample or control per position
	# this is the layout to produce lysate
	def assign_layout(self, user):
		if self.has_lysates():
			raise ValueError(f'{self.batch_name} already has lysates. Remove them before running layout again.')
		control_types = EXTRACT_AND_LIBRARY_CONTROLS
		# sort powder batches by lowest sample ID, then powder batch by reich lab id
		# powder batches are grouped together, and sample numbers are ascending
		powders = LysateBatchLayout.objects.annotate(powder_batch_order=Min('powder_sample__powder_batch__powdersample__sample__reich_lab_id')).filter(lysate_batch=self, control_type=None).order_by('powder_batch_order', 'powder_sample__powder_batch', 'powder_sample__sample__reich_lab_id')
		controls = ControlLayout.objects.filter(control_set=self.control_set, control_type__control_type__in=control_types, active=True).order_by('column', 'row')
		# check count
		if powders.count() + controls.count() > PLATE_WELL_COUNT:
			raise ValueError(f'Too many items for extract layout: {powders.count} powders and {controls.count} controls')
		
		# get existing controls
		existing_controls = LysateBatchLayout.objects.filter(lysate_batch=self, control_type__isnull=False).order_by('column', 'row')
		# examine existing controls for sample numbers
		extract_negative_sample_id, library_negative_sample_id = existing_controls_cleanup(existing_controls, user)
		
		# create new control layout entries
		extract_negative_control_count = 0
		library_negative_control_count = 0
		for control in controls:
			layout_element = LysateBatchLayout(lysate_batch=self, control_type=control.control_type, row=control.row, column=control.column, powder_used_mg=0)
			layout_element.save(save_user=user)

		completed_controls = LysateBatchLayout.objects.filter(lysate_batch=self, control_type__isnull=False).order_by('column', 'row')
		count = 0
		for layout_element in powders:
			# check positions until there is no control
			while True:
				row, column = plate_location(count)
				position = {'row': row, 'column': column}
				layout_element.row = row
				layout_element.column = column
				count += 1
				# if this position is occupied by a control, then move to the next position
				control_free_position = True
				for control in completed_controls:
					if control.same_position(layout_element):
						control_free_position = False
						break
				# if there is no control in this position, we are done with this powder
				if control_free_position:
					break
			layout_element.save(save_user=user)
	
	# Empty wells become library negatives
	def fill_empty_wells_with_library_negatives(self, user):
		# order consistent with plate_location
		existing_layout = LysateBatchLayout.objects.filter(lysate_batch=self).order_by('column', 'row')
		library_negatives = existing_layout.filter(control_type__control_type=LIBRARY_NEGATIVE)
		control_type = ControlType.objects.get(control_type=LIBRARY_NEGATIVE)
		
		# well positions are in [0,95], fill these one per loop pass
		layout_iterator = existing_layout.iterator()
		current_existing = -1
		has_remaining_elements = True
		for next_to_fill in range(PLATE_WELL_COUNT):
			while current_existing < next_to_fill and has_remaining_elements:
				try:
					layout_element = next(layout_iterator)
					current_existing = reverse_plate_location_coordinate(layout_element.row, layout_element.column)
				except StopIteration:
					has_remaining_elements = False
			# this well position is occupied, so proceed to next position
			if current_existing == next_to_fill:
				pass
			else: # this well position is unoccupied, so fill with new library negative
				row, column = plate_location(next_to_fill)
				layout_element = LysateBatchLayout(lysate_batch=self, control_type=control_type, row=row, column=column, powder_used_mg=0, powder_sample=None)
				layout_element.save(save_user=user)
				
	def create_lysates(self, user):
		layout = self.layout_elements()
		duplicate_positions_check_db(layout)
		for layout_element in layout:
			# create lysate entry, if it does not exist
			lysate = create_lysate(layout_element, self, user)
	
	def create_extract_batch(self, batch_name, user):
		layout = self.layout_elements()
		duplicate_positions_check_db(layout)
		try:
			extract_batch = ExtractionBatch.objects.get(batch_name=batch_name)
			raise ValueError(f'ExtractionBatch {batch_name} already exists')
		except ExtractionBatch.DoesNotExist:
			wetlab_staff = WetLabStaff.objects.get(login_user=user)
			extract_batch = ExtractionBatch(batch_name=batch_name,
								protocol = self.protocol,
								technician = wetlab_staff.initials(),
								technician_fk = wetlab_staff,
								control_set = self.control_set)
			extract_batch.save(save_user=user)
			for layout_element in layout:
				lysate = layout_element.lysate
				# create corresponding extract batch layout
				extract_batch_layout_element = ExtractionBatchLayout(extract_batch=extract_batch,
									lysate = lysate,
									control_type = layout_element.control_type,
									lysate_volume_used = (self.protocol.total_lysis_volume * self.protocol.lysate_fraction_extracted),
									row = layout_element.row,
									column = layout_element.column
									)
				extract_batch_layout_element.save(save_user=user)
			
		return extract_batch
		
	def lysates_from_spreadsheet(self, spreadsheet, user):
		layout_elements = self.layout_elements()
		headers, data_rows = spreadsheet_headers_and_data_rows(spreadsheet)
		
		for line in data_rows:
			fields = re.split('\t', line)
			
			well_position = get_spreadsheet_value(headers, fields, 'well_position-')
			#print(well_position)
			temp = TimestampedWellPosition()
			temp.set_position(well_position)
			
			layout_element = layout_elements.get(column=temp.column, row=temp.row)
			layout_element.from_spreadsheet_row(headers, fields, user)
			
	def __str__(self):
		return self.batch_name

class Lysate(Timestamped):
	lysate_id = models.CharField(max_length=50, unique=True, null=False, db_index=True)
	reich_lab_lysate_number = models.PositiveIntegerField(null=True, help_text='Starts at 1 for each sample.')
	powder_sample = models.ForeignKey(PowderSample, null=True, on_delete=models.PROTECT) # if this is null, it's a control
	lysate_batch = models.ForeignKey(LysateBatch, null=True, on_delete=models.CASCADE)
	storage = models.ForeignKey(Storage, on_delete=models.PROTECT, null=True)
	sample = models.ForeignKey(Sample, on_delete=models.PROTECT, null=True)
	
	powder_used_mg = models.FloatField(null=True, help_text='milligrams of bone powder used in lysis')
	total_volume_produced = models.FloatField(null=True, help_text='Total microliters of lysate produced')
	
	plate_id = models.CharField(max_length=12, blank=True, help_text='FluidX rack barcode')
	position = models.CharField(max_length=3, blank=True, help_text='well/tube position in plate/rack')
	barcode = models.CharField(max_length=12, unique=True, null=True, help_text='Physical barcode on FluidX tube', validators=[validate_no_whitespace])
	notes = models.TextField(blank=True)
	
	def clean(self):
		super(Lysate, self).clean()
		# make sure sample is consistent
		if self.powder_sample and self.powder_sample.sample != self.sample:
			raise ValidationError(_('lysate sample is inconsistent with powder sample'))
	
	# Compute how much lysate is left based on original lysate amount generated minus lysate used
	# This prioritizes ExtractionBatchLayout lysate_volume_used values when they exist over extract values. The extract value is the fallback.
	def remaining(self):
		extracts_from_layout = ExtractionBatchLayout.objects.filter(lysate=self, lysate_volume_used__isnull=False)
		lysate_used_layout = extracts_from_layout.aggregate(Sum('lysate_volume_used'))['lysate_volume_used__sum'] if extracts_from_layout.exists() else 0
		# extracts that do not have layout elements yet
		extracts_without_layout = Extract.objects.filter(lysate=self, extractionbatchlayout__isnull=True, lysis_volume_extracted__isnull=False)
		lysate_used_extract = extracts_without_layout.aggregate(Sum('lysis_volume_extracted'))['lysis_volume_extracted__sum'] if extracts_without_layout.exists() else 0

		try:
			return self.total_volume_produced - (lysate_used_layout + lysate_used_extract)
		except:
			return 'Unknown'
		
	# return the highest extract number for this lysate
	# This is not equivalent to how many extracts there are because there are extracts with the number 0. These appear to be failures that were renumbered after failure. 
	def highest_extract(self):
		max_value = Extract.objects.filter(lysate=self).aggregate(Max('reich_lab_extract_number', default=0))['reich_lab_extract_number__max']
		if max_value:
			return max_value
		else:
			return 0
			
	# the direct sample link is validated in clean to be consistent with powder sample 
	def get_sample(self):
		return self.sample
	
# powder -> lysate
# This holds powder that has been weighed in preparation for lysate creation, or lost powder
class LysateBatchLayout(TimestampedWellPosition):
	lysate_batch = models.ForeignKey(LysateBatch, on_delete=models.CASCADE, null=True)
	powder_sample = models.ForeignKey(PowderSample, on_delete=models.CASCADE, null=True)
	control_type = models.ForeignKey(ControlType, on_delete=models.PROTECT, null=True)
	powder_used_mg = models.FloatField(null=True)
	notes = models.TextField(blank=True)
	lysate = models.OneToOneField(Lysate, on_delete=models.SET_NULL, null=True, help_text='Lysate created in this well from powder')
	is_lost = models.BooleanField(default=False)
	powder_batch = models.ForeignKey(PowderBatch, on_delete=models.CASCADE, null=True, help_text='Powder batch where powder was weighed')
	
	def destroy_control(self, user):
		if self.control_type is not None:
			if self.powder_sample is not None:
				to_delete_powder_sample = self.powder_sample
				self.powder_sample = None
				to_delete_sample = to_delete_powder_sample.sample
				if not to_delete_powder_sample.is_control():
					raise ValueError(f'{to_delete_powder_sample.powder_sample_id} does not appear to be a control')
				if not to_delete_sample.is_control():
					raise ValueError(f'{to_delete_sample.reich_lab_id} does not appear to be a control')
				to_delete_powder_sample.delete()
				to_delete_sample.delete()
				self.save(save_user=user)
				
	def clean(self):
		super(LysateBatchLayout, self).clean()
		if self.powder_sample is None and (self.lysate_batch is None or self.control_type is None):
			print('Null powder samples must be extract batch controls')
			raise ValidationError(_(f'Null powder samples must be extract batch controls {self.id}'))
		if self.is_lost and self.lysate_batch is not None:
			raise ValidationError(_('Lost powder cannot have lysate batch.'))
			
	@staticmethod
	def spreadsheet_header(cumulative=False):
		headers = ['well_position-', 
			'lysate_id-',
			'collaborator_id-',
			'powder_batch_name-',
			'powder_used_mg',
			'total_volume_produced',
			'plate_id',
			'barcode',
			'notes']
		if cumulative:
			headers += LysateBatchLayout.spreadsheet_header_powder(cumulative)
		return headers
		
	def to_spreadsheet_row(self, cumulative=False):
		values = []
		values.append(str(self))
		
		values.append(get_value(self.lysate, 'lysate_id'))
		
		collaborator_id = csv_text_escape(self.powder_sample.sample.skeletal_code) if self.powder_sample else ''
		values.append(collaborator_id)
		
		powder_batch_name = self.powder_sample.powder_batch.name if (self.powder_sample and self.powder_sample.powder_batch) else ''
		values.append(powder_batch_name)
		
		values.append(get_value(self.lysate, 'powder_used_mg'))
		values.append(get_value(self.lysate, 'total_volume_produced'))
		values.append(get_value(self.lysate, 'plate_id'))
		fluidx_barcode = get_value(self.lysate, 'barcode')
		values.append(fluidx_barcode if fluidx_barcode else '')
		values.append(get_value(self.lysate, 'notes'))
		
		if cumulative:
			values += self.to_spreadsheet_row_powder(cumulative)
		return values
		
		return values
		
	def from_spreadsheet_row(self, headers, arg_array, user):
		row_lysate_id = arg_array[headers.index('lysate_id-')]
		if self.lysate:
			lysate = self.lysate
			if lysate.lysate_id != row_lysate_id:
				raise ValueError(f'lysate_id mismatch {lysate.lysate_id} {row_lysate_id}')
			lysate.powder_used_mg = float(arg_array[headers.index('powder_used_mg')])
			lysate.total_volume_produced = float(arg_array[headers.index('total_volume_produced')])
			lysate.plate_id = arg_array[headers.index('plate_id')]
			lysate.barcode = fluidx_noread_filter(arg_array[headers.index('barcode')].strip())
			lysate.notes = arg_array[headers.index('notes')]
			lysate.save(save_user=user)
			
	# At the powder batch stage, the wetlab measures powder for lysates.
	# This supports powder sample fields but also includes the powder measure. 
	def spreadsheet_header_powder(cumulative=False):
		return ['lysate_layout_id-'] + PowderSample.spreadsheet_header(cumulative)
	
	def to_spreadsheet_row_powder(self, cumulative=False):
		preparation_method = get_value(self, 'powder_sample', 'sample_prep_protocol', 'preparation_method')
		shipment_name = get_value(self, 'powder_sample', 'sample', 'shipment', 'shipment_name')
		values = [self.id, 
			get_value(self, 'powder_sample', 'powder_sample_id'),
			get_value(self, 'powder_sample', 'sample', 'skeletal_element_category', 'category'),
			get_value(self, 'powder_sample', 'sampling_notes'),
			get_value(self, 'powder_sample', 'total_powder_produced_mg'),
			get_value(self, 'powder_used_mg'),
			get_value(self, 'powder_sample', 'storage_location'),
			get_value(self, 'powder_sample', 'sample_prep_lab'),
			preparation_method,
			shipment_name,
			csv_text_escape(get_value(self, 'powder_sample', 'sample', 'skeletal_code')),
			get_value(self, 'powder_sample', 'sample', 'group_label'),
			get_value(self, 'powder_sample', 'sample', 'notes'),
			get_value(self, 'powder_sample', 'sample', 'notes_2'),
			get_value(self, 'powder_sample', 'sample', 'location_str'),
		]
		if cumulative:
			prep_entry = None
			try:
				prep_entry = SamplePrepQueue.objects.get(powder_batch=self.powder_batch, prepared_powder=self)
			except SamplePrepQueue.DoesNotExist:
				try:
					prep_entry = PowderPrepQueue.objects.get(powder_batch=self.powder_batch, prepared_powder=self)
				except PowderPrepQueue.DoesNotExist:
					pass
			values += queue_to_spreadsheet_row(prep_entry, get_value(self, 'powder_sample', 'sample'))
		return values
		
	def from_spreadsheet_row_powder(self, headers, arg_array, user):
		skeletal_element_category = arg_array[headers.index('skeletal_element_category')]
		if self.powder_sample.sample.skeletal_element_category.category != skeletal_element_category:
			self.powder_sample.sample.skeletal_element_category = SkeletalElementCategory.objects.get(category=skeletal_element_category)
			self.powder_sample.sample.save(save_user=user)
		
		self.powder_sample.sampling_notes = arg_array[headers.index('sampling_notes')]
		self.powder_sample.total_powder_produced_mg = float( arg_array[headers.index('total_powder_produced_mg')])
		self.powder_used_mg = float(arg_array[headers.index('powder_for_extract')])
		self.powder_sample.storage_location = arg_array[headers.index('storage_location')]
		self.powder_sample.sample_prep_lab = arg_array[headers.index('sample_prep_lab')]
		
		preparation_method = arg_array[headers.index('sample_prep_protocol')]
		self.powder_sample.sample_prep_protocol = SamplePrepProtocol.objects.get(preparation_method=preparation_method)
		self.powder_sample.save(save_user=user)
		self.save(save_user=user)
		
@receiver(pre_delete, sender=LysateBatchLayout, dispatch_uid='lysatebatchlayout_delete_signal')
def delete_dependent_lysate(sender, instance, using, **kwargs):
	if instance.lysate:
		instance.lysate.delete()
		
# common header for table starting from either samples or powders
def queue_spreadsheet_header():
	return [
		'Priority',
		'Expected Complexity',
		'Sampling Tech',
		'Sample Prep Lab',
		'UDG',
		'Shipment ID',
		'Collaborator',
		'Skeletal Element',
		'Skeletal Code',
		'Country',
		'Region',
		'Period',
		'Culture',
		'Notes',
		'Notes2',
		'Prep ID'
		]
		
# This could be rolled into an abstract base class for the SamplePrepQueue and PowderPrepQueue, but it should still work as a function and definitely does not require migrations this way
# For cumulative data, we need to produce the same data available for a queue when only a sample is available
def queue_to_spreadsheet_row(queue_item, sample=None):
	if sample == '':
		sample = None
	if sample and queue_item and queue_item.sample != sample:
		raise ValueError(f'Two samples {queue_item.sample.id} {sample.id}')
	elif sample is None: # the default case where we have queue_item entry
		sample = get_value(queue_item, 'sample', default=None)

	if hasattr(queue_item, 'sample_prep_lab'):
		prep_lab = get_value(queue_item, 'sample_prep_lab')
	else: # bone samples are handled in house
		prep_lab = REICH_LAB
	
	return [
		get_value(queue_item, 'priority'),
		get_value(sample, 'expected_complexity', 'description'),
		get_value(queue_item, 'sample_prep_protocol', 'preparation_method'),
		prep_lab,
		get_value(queue_item, 'udg_treatment'),
		get_value(sample, 'shipment', 'shipment_name'),
		get_value(sample, 'collaborator', 'name'),
		get_value(sample, 'skeletal_element'),
		csv_text_escape(get_value(sample, 'skeletal_code')),
		get_value(sample, 'get_country', 'country_name'),
		get_value(sample, 'get_country', 'region'),
		get_value(sample, 'get_periods_str'),
		get_value(sample, 'get_cultures_str'),
		get_value(sample, 'notes'),
		get_value(sample, 'notes_2'),
		get_value(queue_item, 'id'),
	]
		
# Wetlab consumes samples from this queue for powder batches
class SamplePrepQueue(Timestamped):
	priority = models.SmallIntegerField(help_text='Lower is higher priority')
	sample = models.ForeignKey(Sample, on_delete=models.CASCADE)
	sample_prep_protocol = models.ForeignKey(SamplePrepProtocol, on_delete=models.SET_NULL, null=True)
	udg_treatment = models.CharField(max_length=10)
	powder_batch = models.ForeignKey(PowderBatch, null=True, on_delete=models.SET_NULL,)
	powder_sample = models.ForeignKey(PowderSample, null=True, on_delete=models.SET_NULL) # needed to unassign
	prepared_powder = models.OneToOneField(LysateBatchLayout, on_delete=models.SET_NULL, null=True)
	
	# create a PowderSample and assign Reich Lab Sample Number
	def new_reich_lab_powder_sample(self, user):
		SAMPLE_PREP_LAB = 'Reich Lab'
		sample = self.sample
		# if the corresponding sample does not have Reich Lab sample number, then assign it the next one
		if sample.reich_lab_id is None:
			sample.assign_reich_lab_sample_number()
		try:
			if self.powder_sample != None:
				powder_sample = self.powder_sample
			else:
				powder_sample = PowderSample.objects.get(sample=sample, powder_batch=self.powder_batch)
		except PowderSample.DoesNotExist:
			# count how many powder samples for this sample
			existing_powder_samples = PowderSample.objects.filter(sample=sample)
			powder_sample_int = existing_powder_samples.count() + 1
			
			powder_sample_id = f'S{sample.reich_lab_id}.P{powder_sample_int}'
			powder_sample = PowderSample.objects.create(sample=sample, powder_batch=self.powder_batch, powder_sample_id=powder_sample_id)
		powder_sample.sample_prep_protocol=self.sample_prep_protocol
		powder_sample.sample_prep_lab=SAMPLE_PREP_LAB
		powder_sample.save_user = user
		powder_sample.save()
		
		# LysateBatchLayout element for assignment to LysateBatch
		# This represents a tube with powder weighed
		if self.prepared_powder is None:
			prepared_powder = LysateBatchLayout(lysate_batch=None, powder_sample=powder_sample, control_type=None, lysate=None, powder_batch=self.powder_batch)
			prepared_powder.save(save_user=user)
			self.prepared_powder = prepared_powder
		
		self.powder_sample = powder_sample
		self.save_user = user
		self.save()
	
	@staticmethod
	def spreadsheet_header():
		return queue_spreadsheet_header()
		
	# for wetlab spreadsheet, return array to output as tsv
	# order corresponds to the spreadsheet header
	def to_spreadsheet_row(self):
		return queue_to_spreadsheet_row(self)
		
class PowderPrepQueue(Timestamped):
	priority = models.SmallIntegerField(help_text='Lower is higher priority')
	sample = models.ForeignKey(Sample, on_delete=models.CASCADE)
	powder_sample = models.ForeignKey(PowderSample, on_delete=models.SET_NULL, null=True)
	udg_treatment = models.CharField(max_length=10)
	powder_batch = models.ForeignKey(PowderBatch, null=True, on_delete=models.SET_NULL, help_text='Powder batch where weighed for lysate')
	prepared_powder = models.OneToOneField(LysateBatchLayout, on_delete=models.SET_NULL, null=True)
	sample_prep_protocol = models.ForeignKey(SamplePrepProtocol, on_delete=models.SET_NULL, null=True)
	sample_prep_lab = models.CharField(max_length=50, blank=True, help_text='Name of lab where bone powder was produced')
	
	# this always creates a new object for assignment to LysateBatch, in case we want more than one lysate for the sample powder sample
	def create_prepared_powder(self, user):
		self.powder_sample.sample.assign_reich_lab_sample_number()
		# LysateBatchLayout element for assignment to LysateBatch
		# This represents a tube with powder weighed
		prepared_powder = LysateBatchLayout(lysate_batch=None, powder_sample=powder_sample, control_type=None, lysate=None)
		prepared_powder.save(save_user=user)
		self.prepared_powder = prepared_powder
		self.save(save_user=user)
		
	# create a PowderSample and assign Reich Lab Sample Number
	def new_reich_lab_powder_sample(self, user):
		if self.powder_batch is None:
			raise ValueError('Cannot create from PowderPrepQueue objects without powder batch')
		# if the corresponding sample does not have Reich Lab sample number, then assign it the next one
		self.sample.assign_reich_lab_sample_number()
		
		try:
			if self.powder_sample != None:
				powder_sample = self.powder_sample
			else:
				powder_sample = PowderSample.objects.get(sample=self.sample, powder_batch=self.powder_batch)
		except PowderSample.DoesNotExist: # create a powder sample entry
			# count how many powder samples for this sample
			existing_powder_samples = PowderSample.objects.filter(sample=self.sample)
			powder_sample_int = existing_powder_samples.count() + 1
			
			powder_sample_id = f'S{self.sample.reich_lab_id}.P{powder_sample_int}'
			powder_sample = PowderSample.objects.create(sample=self.sample, powder_batch=self.powder_batch, powder_sample_id=powder_sample_id)
		powder_sample.sample_prep_protocol=self.sample_prep_protocol
		powder_sample.sample_prep_lab = self.sample_prep_lab
		powder_sample.save(save_user=user)
		
		# LysateBatchLayout element for assignment to LysateBatch
		# This represents a tube with powder weighed
		if self.prepared_powder is None:
			prepared_powder = LysateBatchLayout(lysate_batch=None, powder_sample=powder_sample, control_type=None, lysate=None, powder_batch=self.powder_batch)
			prepared_powder.save(save_user=user)
			self.prepared_powder = prepared_powder
		
		self.powder_sample = powder_sample
		self.save_user = user
		self.save()
	
	@staticmethod
	def spreadsheet_header():
		return queue_spreadsheet_header()
		
	def to_spreadsheet_row(self):
		return queue_to_spreadsheet_row(self)
	
class ExtractionBatch(Timestamped):
	batch_name = models.CharField(max_length=50, unique=True, help_text='Usually ends with _RE')
	protocol = models.ForeignKey(ExtractionProtocol, on_delete=models.PROTECT, null=True)
	technician = models.CharField(max_length=50, blank=True)
	technician_fk = models.ForeignKey(WetLabStaff, on_delete=models.SET_NULL, null=True)
	date = models.DateField(null=True)
	robot = models.CharField(max_length=20, blank=True)
	note = models.TextField(blank=True)
	layout = models.ManyToManyField(Lysate, through='ExtractionBatchLayout', related_name='lysate_assignment')
	control_set = models.ForeignKey(ControlSet, on_delete=models.SET_NULL, null=True)
	rotated = models.BooleanField(default=False, help_text='True for second extract plates that are rotated 180 degrees')
	
	OPEN = 0
	IN_PROGRESS = 100
	CLOSED = 200
	STOP = 1000
	
	EXTRACT_BATCH_STATES = (
		(OPEN, 'Open'),
		(IN_PROGRESS, 'In progress'),
		(CLOSED, 'Closed'),
		(STOP, 'Stop')
	)
	status = models.PositiveSmallIntegerField(default = OPEN, choices=EXTRACT_BATCH_STATES)

	def clean(self):
		super(ExtractionBatch, self).clean()
		for extract in Extract.objects.filter(extract_batch=self):
			extract.clean()
		layout_elements = self.layout_elements()
		for layout_element in layout_elements:
			layout_element.clean()
		if self.status == self.CLOSED:
			validate_single_occupancy_layout(layout_elements)

	# convenience
	def layout_elements(self):
		return ExtractionBatchLayout.objects.filter(extract_batch=self).exclude(extract_batch=None).order_by('column', 'row', 'extract__sample__reich_lab_id')
	
	# return string representing status. For templates
	def get_status(self):
		for state_int, state_name in self.EXTRACT_BATCH_STATES:
			if state_int == self.status:
				return state_name
		raise ValueError(f'No extract batch status {self.status}')
	
	# retain only lysates in layout_element_ids
	# in addition, preserve controls
	def restrict_layout_elements(self, layout_element_ids):
		to_clear = ExtractionBatchLayout.objects.filter(extract_batch=self).exclude(id__in=layout_element_ids).exclude(control_type__isnull=False)
		to_clear.delete()
		
	def create_extracts(self, user):
		# order matters for the creation of controls without prior existing lysates
		layout = self.layout_elements()
		duplicate_positions_check_db(layout)
		# create extracts
		for layout_element in layout:
			extract = layout_element.create_extract_from_lysate(user)
	
	def create_library_batch(self, batch_name, user):
		layout = self.layout_elements()
		duplicate_positions_check_db(layout)
		try:
			library_batch = LibraryBatch.objects.get(name=batch_name)
			raise ValueError(f'LibraryBatch {batch_name} already exists')
		except LibraryBatch.DoesNotExist:
			wetlab_staff = WetLabStaff.objects.get(login_user=user)
			library_batch = LibraryBatch(name=batch_name,
								technician = wetlab_staff.initials(),
								technician_fk = wetlab_staff,
								control_set=self.control_set,
								rotated=self.rotated
								)
			library_batch.save(save_user=user)

			# layout for library batch with same layout
			for layout_element in layout:
				# create corresponding library batch layout element
				library_batch_layout_element = LibraryBatchLayout(library_batch=library_batch,
									extract=layout_element.extract,
									control_type = layout_element.control_type,
									row = layout_element.row,
									column = layout_element.column
					)
				library_batch_layout_element.save(save_user=user)
		return library_batch
				
	def rotate(self, user):
		layout_elements = self.layout_elements()
		rotate_plate(layout_elements, user)
		self.rotated = not self.rotated
		self.save(save_user=user)
	
	def extracts_from_spreadsheet(self, spreadsheet, user):
		layout_elements = self.layout_elements()
		headers, data_rows = spreadsheet_headers_and_data_rows(spreadsheet)
			
		for line in data_rows:
			fields = re.split('\t', line)
			
			well_position = get_spreadsheet_value(headers, fields, 'well_position-')
			#print(well_position)
			temp = TimestampedWellPosition()
			temp.set_position(well_position)
			
			layout_element = layout_elements.get(column=temp.column, row=temp.row)
			layout_element.from_spreadsheet_row(headers, fields, user)
	
	def add_lysate(self, lysate_obj, row, column, user):
		# The target well should currently be empty
		try:
			existing = ExtractionBatchLayout.objects.get(extract_batch=self, row=row, column=column)
			# it is acceptable if the lysate is already in this position
			if existing.lysate != lysate_obj:
				raise ValueError(f'{row}{column} in {self.batch_name} is unexpectedly occupied')
		except ExtractionBatchLayout.DoesNotExist:
			lysate_volume_used = (self.protocol.total_lysis_volume * self.protocol.lysate_fraction_extracted)
			layout_element = ExtractionBatchLayout(extract_batch=self, 
								lysate=lysate_obj, lysate_volume_used=lysate_volume_used, 
								row=row, 
								column=column)
			layout_element.save(save_user=user)
		# ExtractionBatchLayout.MultipleObjectsReturned is intentionally not caught
		
	# Extract batches created from lysate batches reuse the controls. 
	# This sets controls for batches starting from this point. 
	# The wetlab calls these Crowds. 
	def set_controls(self, user):
		control_types = EXTRACT_AND_LIBRARY_CONTROLS
		controls = ControlLayout.objects.filter(control_set=self.control_set, control_type__control_type__in=control_types, active=True).order_by('column', 'row')
		
		existing_controls = ExtractionBatchLayout.objects.filter(extract_batch=self, control_type__isnull=False).order_by('column', 'row')
		# examine existing controls for sample numbers and remove existing 
		extract_negative_sample_id, library_negative_sample_id = existing_controls_cleanup(existing_controls, user)
		
		# create new control layout entries
		for control in controls:
			layout_element = ExtractionBatchLayout(extract_batch=self, control_type=control.control_type, row=control.row, column=control.column)
			
			# Skip creating powder samples and lysates for controls because these do not really exist
			layout_element.lysate_volume_used = 0
			layout_element.save(save_user=user)
			
	def crowd_spreadsheet(self, spreadsheet, user):
		self.set_controls(user)
		headers, data_row_fields = spreadsheet_headers_and_data_row_fields(spreadsheet)
		skipped_text = ''

		# Spreadsheet contains either Lysate or Library column to identify lysates
		use_lysate_ids = None
		if 'Lysate' in headers:
			use_lysate_ids = True
		elif 'Library' in headers:
			use_lysate_ids = False
		else:
			raise ValueError("Spreadsheet needs either 'Lysate' or 'Library'")
		
		for line in data_row_fields:
			position_str = get_spreadsheet_value(headers, line, 'Position')
			position = TimestampedWellPosition()
			position.set_position(position_str)
			
			lysate = None
			object_str = None
			if use_lysate_ids:
				object_str = get_spreadsheet_value(headers, line, 'Lysate')
				if object_str.startswith('S'): # ignore controls and nonsamples
					try:
						lysate = Lysate.objects.get(lysate_id=object_str)
					except Lysate.DoesNotExist:
						raise ValueError(f'{object_str} not found')
			else:
				object_str = get_spreadsheet_value(headers, line, 'Library')
				if object_str.startswith('S'): # ignore controls and nonsamples
					try:
						library = Library.objects.get(reich_lab_library_id=object_str)
						lysate = library.extract.lysate
					except Library.DoesNotExist:
						raise ValueError(f'{object_str} not found')

			if lysate is not None:
				self.add_lysate(lysate, position.row, position.column, user)
			else:
				skipped_text += f'Crowd spreadsheet skipping: {str(position)} "{object_str}"\n'
				 
		return skipped_text
	
class Extract(Timestamped):
	extract_id = models.CharField(max_length=50, unique=True, db_index=True)
	reich_lab_extract_number = models.PositiveIntegerField(null=True, help_text='Starts at 1 for each lysate or sample if no lysate exists.')
	lysate = models.ForeignKey(Lysate, on_delete=models.PROTECT, null=True)
	sample = models.ForeignKey(Sample, on_delete=models.PROTECT, null=True)
	lysate_batch = models.ForeignKey(LysateBatch, null=True, on_delete=models.PROTECT)
	extract_batch = models.ForeignKey(ExtractionBatch, null=True, on_delete=models.CASCADE)
	storage = models.ForeignKey(Storage, on_delete=models.PROTECT, null=True)
	lysis_volume_extracted = models.FloatField(null=True)
	#extract_volume_remaining = models.FloatField(null=True)
	notes = models.TextField(blank=True)
	storage_location = models.TextField(blank=True)
	extraction_lab = models.CharField(max_length=50, blank=True, help_text='Name of lab where DNA extraction was done')
	
	def clean(self):
		super(Extract, self).clean()
		if self.sample and self.lysate and self.sample != self.lysate.get_sample():
			raise ValidationError(_('Extract has sample mismatch'))
	
	# ensure this extract has a Reich lab sample number
	def ensure_ids(self):
		sample = self.get_sample()
		if sample is not None:
			self.sample = sample
			self.save()
			sample.assign_reich_lab_sample_number()
		
	def num_libraries(self):
		return self.library_set.count()

	def highest_library(self):
		max_value = Library.objects.filter(extract=self).aggregate(Max('reich_lab_library_number', default=0))['reich_lab_library_number__max']
		if max_value:
			return max_value
		else:
			return 0
		
	def get_sample(self):
		if self.sample:
			return self.sample
		elif self.lysate:
			return self.lysate.get_sample()
		return None
		
	# Compute how much extract is left based on original extract amount generated minus:
	# 1. extract used to make libraries
	# 2. lost extract
	def remaining(self):
		extract_used = 0
		# Rebecca kept track of extract used in libraries
		# potential improvement is to move all of these computations into LibraryBatchLayout objects
		libraries = Library.objects.filter(extract=self)
		for library in libraries:
			single_library_extract_used = library.get_ul_extract_used()
			# if there is a library we don't know report None
			if single_library_extract_used is None:
				return None 
			else:
				extract_used += library.ul_extract_used
		# Lost extract is in LibraryBatchLayout
		lost_extracts = LibraryBatchLayout.objects.filter(extract=self, library_batch=None)
		for lost in lost_extracts:
			extract_used += lost.ul_extract_used
		extract_remaining = get_value(self, 'extract_batch', 'protocol', 'final_extract_volume', default=-1) - extract_used
		return extract_remaining
		
	# used for paper reporting, this is the total amount of powder extracted for a source lysate
	def total_extraction_powder(self):
		old_powder = self.extractionbatchlayout.powder_used_mg 
		if old_powder and old_powder > 0:
			return old_powder
		return self.lysate.powder_used_mg
	
# lysate -> extract
# for old batches, powder -> extract
class ExtractionBatchLayout(TimestampedWellPosition):
	extract_batch = models.ForeignKey(ExtractionBatch, on_delete=models.CASCADE, null=True) # use a null extract batch to mark lost lysate
	lysate = models.ForeignKey(Lysate, on_delete=models.CASCADE, null=True)
	control_type = models.ForeignKey(ControlType, on_delete=models.PROTECT, null=True)
	lysate_volume_used = models.FloatField(null=True) # for lost only, until we can migrate all values in extracts
	notes = models.TextField(blank=True)
	extract = models.OneToOneField(Extract, on_delete=models.SET_NULL, null=True, help_text='extract created in this well location')
	# fields for old batches
	powder_sample = models.ForeignKey(PowderSample, on_delete=models.CASCADE, null=True)
	powder_used_mg = models.FloatField(null=True)
	#powder_batch = models.ForeignKey(PowderBatch, on_delete=models.CASCADE, null=True, help_text='Powder batch where powder was weighed')

	def clean(self):
		# extract batches should match
		if self.extract_batch and self.extract and self.extract.extract_batch:
			if self.extract_batch != self.extract.extract_batch:
				raise ValidationError(_(f'extract batch mismatch {str(self.extract_batch)} {str(self.extract.extract_batch)}'), code='invalid')
		# this can map either lysate xor powder_sample to an extract
		if self.control_type is None:
			if self.lysate is not None and self.powder_sample is not None:
				raise ValidationError(_('Cannot have both lysate and powder'), code='invalid')
			elif self.lysate is None and self.powder_sample is None:
				# TODO External extracts currently have extract batches, which is not necessary. We should be able to remove these, and validate all entries independent of lab
				if self.extract:
					if 'Reich' in self.extract.extraction_lab:
						raise ValidationError(_('Non controls must have a lysate or powder'), code='invalid')
		else:
			if (self.lysate and self.lysate.sample and self.lysate.sample.control is None) or (self.powder_sample and self.powder_sample.sample.control is None):
				raise ValidationError(_('Controls cannot have samples (%(lysate)s)'), code='invalid', params={'lysate', self.lysate.lysate_id})
	
	@staticmethod
	def spreadsheet_header(cumulative=False):
		 headers = ['well_position-', 
			'extract_id-',
			'fluidx_barcode-',
			'lysis_volume_extracted',
			'notes',
			#'storage_location',
			]
		 if cumulative:
			 headers += LysateBatchLayout.spreadsheet_header(cumulative)
		 
		 return headers
		
	def to_spreadsheet_row(self, cumulative=False):
		field_list = ExtractionBatchLayout.spreadsheet_header()
		values = []
		values.append(str(self)) # well position
		values.append(get_value(self.extract, 'extract_id'))
		values.append(get_value(self.lysate, 'barcode'))
		values.append(get_value(self.extract, 'lysis_volume_extracted'))
		values.append(get_value(self.extract, 'notes'))
		
		if cumulative:
			additional_values = None
			if self.lysate:
				try:
					lysate_layout_element = LysateBatchLayout.objects.exclude(lysate__lysate_batch__batch_name__startswith='Crowd').get(lysate=self.lysate, lysate__lysate_batch__status=LysateBatch.CLOSED)
					additional_values = lysate_layout_element.to_spreadsheet_row(cumulative)
				except LysateBatchLayout.DoesNotExist:
					pass
				except LysateBatchLayout.MultipleObjectsReturned:
					raise ValueError(f'{self.lysate.lysate_id} has multiple lysate batch layout')
			if additional_values is None:
				additional_values = empty_values(LysateBatchLayout.spreadsheet_header(cumulative))
			values += additional_values
		return values
		
	def from_spreadsheet_row(self, headers, arg_array, user):
		row_extract_id = get_spreadsheet_value(headers, arg_array, 'extract_id-')
		if self.extract:
			extract = self.extract
			if extract.extract_id != row_extract_id:
				raise ValueError(f'extract_id mismatch {extract.extract_id} {row_extract_id}')
			extract.lysis_volume_extracted = float(get_spreadsheet_value(headers, arg_array, 'lysis_volume_extracted'))
			extract.notes = get_spreadsheet_value(headers, arg_array, 'notes')
			extract.save(save_user=user)
			
	def create_extract_from_lysate(self, user):
		lysate = self.lysate
		
		# missing data
		if self.control_type is None and lysate is None:
			return None
		elif self.control_type is not None and self.control_type.control_type == LIBRARY_POSITIVE:
			return None
		elif self.extract is not None: # extract was already created
			return self.extract
		else:
			extract_batch = self.extract_batch
			# library negatives have no lysis volume
			is_library_negative = (self.control_type is not None) and  (self.control_type.control_type == LIBRARY_NEGATIVE)
			lysis_volume_extracted = extract_batch.protocol.total_lysis_volume * extract_batch.protocol.lysate_fraction_extracted if not is_library_negative else 0
			
			# Generating from lysates (either real or control)
			if self.control_type is None or lysate is not None:
				if lysate.powder_sample:
					sample = lysate.powder_sample.sample
				else:
					sample = None
				next_extract_number = lysate.highest_extract() +1
				prior_id = str(lysate.lysate_id)
				
			else: # controls
				sample = None
				next_extract_number = 1 # each control produces its own extract
				# count how many existing controls of this type exist already as extract products to distinctly name each control
				num_existing_extracts = ExtractionBatchLayout.objects.filter(extract_batch=self.extract_batch, control_type=self.control_type, extract__isnull=False).count()
				prior_id = control_name_string(self.extract_batch.batch_name, self.control_type, num_existing_extracts)
			extract_id = f'{prior_id}.E{next_extract_number}'
			print(f'created extract id {extract_id}')
			extract = Extract(extract_id=extract_id,
						reich_lab_extract_number=next_extract_number,
						lysate=lysate,
						sample=sample,
						extract_batch=extract_batch,
						lysis_volume_extracted=lysis_volume_extracted,
						extraction_lab=REICH_LAB)
			extract.save(save_user=user)
			
			self.extract = extract
			self.lysate_volume_used = lysis_volume_extracted
			self.save(save_user=user)
			return extract
			
	def destroy_control(self, user):
		if self.control_type is not None:
			if self.lysate is not None:
				raise NotImplementedError('Not expecting to destroy_control for ExtractionBatch layouts')

	def get_sample(self):
		if self.lysate:
			return self.lysate.get_sample()
		elif self.powder_sample:
			return self.sample
		else:
			return None
			
@receiver(pre_delete, sender=ExtractionBatchLayout, dispatch_uid='extractionbatchlayout_delete_signal')
def delete_dependent_extract(sender, instance, using, **kwargs):
	if instance.extract:
		instance.extract.delete()
	
class LibraryProtocol(Timestamped):
	name = models.CharField(max_length=50, unique=True)
	start_date = models.DateField(null=True)
	end_date = models.DateField(null=True)
	description = models.TextField(blank=True)
	manuscript_summary = models.CharField(max_length=50, blank=True)
	protocol_reference = models.TextField(blank=True)
	manual_robotic = models.CharField(max_length=20, blank=True)
	volume_extract_used_standard = models.FloatField(null=True)
	
	udg_treatment = models.CharField(max_length=10, null=True)
	library_type = models.CharField(max_length=2, null=True)
	active = models.BooleanField(default=True)

# Create the library corresponding
# we create library for library positive for record keeping if there is no extract
def create_library_from_extract(layout_element, user, *, i5=None, i7=None, ul_extract_used=None):
	library_batch = layout_element.library_batch
	extract = layout_element.extract
	sample = extract.sample if extract else None
	
	# TODO check existing extract amount
	if ul_extract_used is None:
		ul_extract_used = library_batch.protocol.volume_extract_used_standard

	# barcodes/indices
	if library_batch.protocol.library_type == 'ds':
		int_position = reverse_plate_location_coordinate(layout_element.row, layout_element.column)
		p5_qstr, p7_qstr = barcodes_for_location(int_position, library_batch.p7_offset)
		p5_barcode = Barcode.objects.get(label = p5_qstr)
		p7_barcode = Barcode.objects.get(label = p7_qstr)
	elif library_batch.protocol.library_type == 'ss':
		# indices are assigned in arguments, or deferred and loaded later
		p5_barcode = None
		p7_barcode = None
	else:
		raise ValueError(f'unhandled library type {library_batch.protocol.library_type}')

	if layout_element.library is not None:
		layout_element.library.p5_barcode = p5_barcode
		layout_element.library.p7_barcode = p7_barcode
		layout_element.library.p5_index = i5
		layout_element.library.p7_index = i7
		layout_element.library.save(save_user=user)
		layout_element.ul_extract_used = layout_element.library.ul_extract_used
		layout_element.save(save_user=user)
	else:
		if extract:
			existing_libraries = extract.highest_library()
			next_library_number = existing_libraries + 1
			reich_lab_library_id = f'{extract.extract_id}.L{next_library_number}'
		elif layout_element.control_type.control_type == LIBRARY_POSITIVE:
			num_existing = LibraryBatchLayout.objects.filter(library_batch=library_batch, library__isnull=False, control_type__control_type=LIBRARY_POSITIVE).count()
			next_library_number = num_existing + 1
			reich_lab_library_id = f'LP{library_batch.id}.L{next_library_number}'
		# control starting from this step (Mob)
		elif layout_element.control_type.control_type == LIBRARY_NEGATIVE:
			# library negative controls with already created libraries
			num_existing = LibraryBatchLayout.objects.filter(library_batch=library_batch, library__isnull=False, control_type__control_type=LIBRARY_NEGATIVE).count()
			next_library_number = 1
			reich_lab_library_id = f'{control_name_string(library_batch.name, layout_element.control_type, num_existing)}.L{next_library_number}'
		else:
			raise ValueError(f'Unexpected case in creating library, neither extract nor library positive/negative {str(layout_element)} {layout_element.id}')
			
		library = Library(sample = sample,
						extract = extract,
						library_batch = library_batch,
						reich_lab_library_id = reich_lab_library_id,
						reich_lab_library_number = next_library_number,
						udg_treatment = library_batch.protocol.udg_treatment,
						library_type = library_batch.protocol.library_type,
						library_prep_lab = REICH_LAB,
						ul_extract_used = ul_extract_used,
						p5_index = i5,
						p7_index = i7,
						p5_barcode = p5_barcode,
						p7_barcode = p7_barcode
					)
		if library_batch.protocol.library_type != 'ss': # ss indices can be assigned later
			library.clean()
		library.save(save_user=user)
		layout_element.library = library
		layout_element.ul_extract_used = library.ul_extract_used
		layout_element.save(save_user=user)
	return layout_element.library
	
def validate_odd(value):
	if value % 2 != 1:
		raise ValidationError(
			_('%(value)s is not an odd number'),
			params={'value': value},
		)
	
def validate_even(value):
	if value % 2 != 0:
		raise ValidationError(
			_('%(value)s is not an even number'),
			params={'value': value},
		)

class LibraryBatch(Timestamped):
	name = models.CharField(max_length=150, unique=True, help_text='Usually ends with _DS or _SS')
	protocol = models.ForeignKey(LibraryProtocol, on_delete=models.PROTECT, null=True)
	technician = models.CharField(max_length=50, blank=True)
	prep_date = models.DateField(null=True)
	prep_note = models.TextField(blank=True)
	prep_robot = models.CharField(max_length=20, blank=True)
	cleanup_robot = models.CharField(max_length=20, blank=True)
	cleanup_person = models.CharField(max_length=50, blank=True)
	cleanup_date =  models.DateField(null=True)
	qpcr_machine = models.CharField(max_length=20, blank=True)
	technician_fk = models.ForeignKey(WetLabStaff, on_delete=models.SET_NULL, null=True)
	control_set = models.ForeignKey(ControlSet, on_delete=models.SET_NULL, null=True)
	rotated = models.BooleanField(default=False, help_text='True for second extract plates that are rotated 180 degrees')
	tip_batch = models.CharField(max_length=50, blank=True)
	
	# The offset determines completely the layout of barcodes for the library batch because the wetlab uses a system where the p5 barcodes are placed in the same location for all plates
	# If we need to handle arbitrary layouts, migrate this state into barcodes in the layout objects 
	p7_offset = models.SmallIntegerField(null=True, validators=[MinValueValidator(0), MaxValueValidator(PLATE_WELL_COUNT_HALF-1), validate_even], help_text='Must be even in [0,46]')
	
	OPEN = 0
	IN_PROGRESS = 100
	CLOSED = 200
	STOP = 1000
	LIBRARY_BATCH_STATES = (
		(OPEN, 'Open'),
		(IN_PROGRESS, 'In progress'),
		(CLOSED, 'Closed'),
		(STOP, 'Stop')
	)
	status = models.PositiveSmallIntegerField(default = OPEN, choices=LIBRARY_BATCH_STATES)
	
	# return string representing status. For templates
	def get_status(self):
		for state_int, state_name in self.LIBRARY_BATCH_STATES:
			if state_int == self.status:
				return state_name
		raise ValueError(f'No library batch status {self.status}')
		
	def clean(self):
		super(LibraryBatch, self).clean()
		layout_elements = self.layout_elements()
		for layout_element in layout_elements:
			layout_element.clean()
		if self.status == self.CLOSED:
			if self.prep_date is None:
				raise ValidationError(_('Closed library batch needs prep date'))
			for library in Library.objects.filter(library_batch=self):
				library.clean()

			validate_single_occupancy_layout(layout_elements)
		if get_value(self.protocol, 'library_type') == 'ds' and self.p7_offset is None:
			raise ValidationError(_('DS library batch needs P7 offset'))
	
	def check_p7_offset(self):
		if self.protocol.library_type == 'ds' and (self.p7_offset is None or self.p7_offset < 0 or self.p7_offset >= PLATE_WELL_COUNT_HALF):
			raise ValidationError(_(f'p7_offset is out of range: {self.p7_offset}'))
			
	# convenience 
	def layout_elements(self):
		return LibraryBatchLayout.objects.filter(library_batch=self).exclude(library_batch=None).order_by('column', 'row', 'library__sample__reich_lab_id')

	def rotate(self, user):
		rotate_plate(self.layout_elements(), user)
		self.rotated = not self.rotated
		self.save(save_user=user)
	
	def create_libraries(self, user):
		self.check_p7_offset()
		layout = self.layout_elements()
		duplicate_positions_check_db(layout)
		
		with transaction.atomic():
			for layout_element in layout:
				create_library_from_extract(layout_element, user)
			
	def get_robot_layout(self):
		self.check_p7_offset()
		entries = []
		for position in range(PLATE_WELL_COUNT):
			row, column = plate_location(position) # for example, A1
			destination = f'{row}{column}'
			p5, p7 = barcodes_for_location(position, self.p7_offset) # robot needs p7. p5 is already known for each location. 
			source = p7_qbarcode_source(p7)
			entries.append([source, destination, 1]) # TODO fix elements
		return entries
			
	# extract_ids are numeric primary key
	# currently this unassigns only
	def restrict_layout_elements(self, layout_ids, user):
		# remove extracts that are assigned but preserve controls
		to_clear = LibraryBatchLayout.objects.filter(library_batch=self).exclude(id__in=layout_ids).exclude(control_type__isnull=False)
		to_clear.delete()

	# Library batches created from extract batches reuse the controls.
	# This sets controls for batches starting from this point.
	# The wetlab calls these Mobs.
	def set_controls(self, user, rotate=False):
		print(f'set controls rotate {rotate}')
		# extract controls are assigned explicitly, not populated from control set
		control_types = EXTRACT_AND_LIBRARY_CONTROLS
		controls = ControlLayout.objects.filter(control_set=self.control_set, control_type__control_type__in=control_types, active=True).order_by('column', 'row')

		existing_controls = LibraryBatchLayout.objects.filter(library_batch=self, control_type__control_type__in=control_types).order_by('column', 'row')
		# examine existing controls for sample numbers and remove existing
		extract_negative_sample_id, library_negative_sample_id = existing_controls_cleanup(existing_controls, user)

		# create new control layout entries for library controls
		for control in controls:
			# Mobs extract negative controls are replaced by library negative controls
			control_type = control.control_type
			if control_type.control_type == EXTRACT_NEGATIVE:
				control_type = ControlType.objects.get(control_type=LIBRARY_NEGATIVE)
			layout_element = LibraryBatchLayout(library_batch=self, control_type=control_type, row=control.row, column=control.column)
			if rotate:
				layout_element.rotate()

			layout_element.ul_extract_used = 0
			layout_element.save(save_user=user)
		
	@transaction.atomic
	def libraries_from_spreadsheet(self, spreadsheet, user):
		headers, data_rows = spreadsheet_headers_and_data_rows(spreadsheet)
		
		for line in data_rows:
			fields = re.split('\t', line)
			
			well_position = get_spreadsheet_value(headers, fields, 'well_position-')
			temp = TimestampedWellPosition()
			temp.set_position(well_position)
			
			layout_element = self.layout_elements().get(column=temp.column, row=temp.row)
			layout_element.from_spreadsheet_row(headers, fields, user)
		
	@transaction.atomic
	def create_capture(self, capture_name, other_library_batches, user):
		# fail if a library batch is not ready
		for library_batch in other_library_batches:
			print(library_batch.name)
			if library_batch.status != LibraryBatch.CLOSED:
				raise ValueError(f'{library_batch.name} status is "{library_batch.get_status()}"')
		
		# create capture
		capture_plate = CaptureOrShotgunPlate.objects.create(name=capture_name,
				technician = self.technician,
				technician_fk = self.technician_fk,
			)
		
		# copy from library layout
		other_library_batches_flat = other_library_batches.values_list('id', flat=True)
		to_copy = LibraryBatchLayout.objects.filter(library_batch__in=([self] + [x for x in other_library_batches_flat]), library_batch__status=LibraryBatch.CLOSED).exclude(control_type__control_type=LIBRARY_POSITIVE)
		for x in to_copy:
			copied = CaptureLayout(capture_batch = capture_plate, 
								row = x.row,
								column = x.column,
								library = x.library,
								control_type = x.control_type
								)
			if x.library_batch.rotated:
				copied.rotate() # unrotate
			copied.save(save_user=user)
		# control changes for capture
		# 1. Move library negative in H12 to H9
		# This transformation should be in the control layout but is hard-coded for now
		library_negatives = CaptureLayout.objects.filter(capture_batch=capture_plate, control_type__control_type=LIBRARY_NEGATIVE).order_by('column', 'row')
		#print(f'{len(library_negatives)} library_negatives')
		for to_move in library_negatives.filter(row='H', column=12):
			to_move.row = 'H'
			to_move.column = 9
			to_move.save(save_user=user)
		#print(f'{to_move} {destination}')
		# 2. Replace library positive with PCR negative (G12)
		if self.protocol.library_type == 'ds':
			pcr_negative_position = ControlLayout.objects.get(control_set=self.control_set, control_type__control_type=PCR_NEGATIVE)
			pcr_negative = CaptureLayout(capture_batch=capture_plate,
								control_type=pcr_negative_position.control_type, row=pcr_negative_position.row, column=pcr_negative_position.column)
			pcr_negative.save(save_user=user)
		# 3. capture positive in H12
		# TODO shotgun does not get a capture positive. Instead it gets a second PCR negative
		# capture positive depends upon library type
		if self.protocol.library_type == 'ds':
			capture_positive_position = ControlLayout.objects.get(control_set=self.control_set, control_type__control_type=CAPTURE_POSITIVE)
			capture_positive_library = Library.objects.get(reich_lab_library_id=CAPTURE_POSITIVE_LIBRARY_NAME_DS)
			capture_positive = CaptureLayout(capture_batch=capture_plate,
								   control_type=capture_positive_position.control_type, row=capture_positive_position.row, column=capture_positive_position.column,
								   library = capture_positive_library)
			capture_positive.save(save_user=user)
		else:
			#raise NotImplementedError(f'Unimplemented capture positive for library type {self.protocol.library_type}')
			pass # TODO wetlab does not have single-stranded capture positive yet
		
	def assign_extract(self, extract, row, column, control_type=None, user=None):
		if control_type == None:
		# ensure this extract has a sample number
			extract.ensure_ids()
		library_batch_layout_element, created = LibraryBatchLayout.objects.get_or_create(library_batch=self,
								row = row,
								column = column)
		if not created and extract and extract != library_batch_layout_element.extract:
			raise ValueError(f'{row}{column} {get_value(extract, "extract_id")} -> {library_batch_layout_element.extract.extract_id}')
		library_batch_layout_element.extract = extract
		library_batch_layout_element.control_type = control_type
		library_batch_layout_element.save(save_user=user)
		return library_batch_layout_element

	@transaction.atomic
	def load_mob_layout(self, spreadsheet_file, user, *, library_ids=False, controls=False, rotate_controls=False, rotate=False, external_extraction_lab='Pinhasi Lab'):
		"""Assign extracts and controls from a tab-separated spreadsheet with headers Position and Extract (mob layout)."""
		if self.status != self.OPEN:
			raise ValidationError(_('Mob layout can only be loaded for an open library batch (current status: %(status)s).'), params={'status': self.get_status()})
		extract_negative_control_type = ControlType.objects.get(control_type=EXTRACT_NEGATIVE)
		library_negative_control_type = ControlType.objects.get(control_type=LIBRARY_NEGATIVE)
		library_positive_control_type = ControlType.objects.get(control_type=LIBRARY_POSITIVE)

		if controls:
			self.set_controls(user, rotate_controls)

		headers, data_row_fields = spreadsheet_headers_and_data_row_fields(spreadsheet_file)
		if 'Position' not in headers or 'Extract' not in headers:
			raise ValidationError(_('Spreadsheet must include Position and Extract columns in the header row.'))

		for line in data_row_fields:
			well_position = get_spreadsheet_value(headers, line, 'Position').strip()
			id_to_parse = get_spreadsheet_value(headers, line, 'Extract').strip()
			if not well_position and not id_to_parse:
				continue
			position = TimestampedWellPosition()
			position.set_position(well_position)
			if rotate:
				position.rotate()
			if id_to_parse.startswith('S'):
				try:
					extract = Extract.objects.get(extract_id=id_to_parse)
				except Extract.DoesNotExist as e:
					if library_ids:
						library = Library.objects.get(reich_lab_library_id=id_to_parse)
						extract = library.extract
					else:
						raise e
				self.assign_extract(extract, position.row, position.column, user=user)
			elif id_to_parse.startswith('control_extract'):
				extract = Extract.objects.get(extract_id=id_to_parse)
				self.assign_extract(extract, position.row, position.column, extract_negative_control_type, user=user)
			elif id_to_parse == LIBRARY_NEGATIVE:
				self.assign_extract(None, position.row, position.column, library_negative_control_type, user=user)
			elif id_to_parse == 'Contl.Positive':
				LibraryBatchLayout.objects.create(library_batch=self, extract=None, control_type=library_positive_control_type, row=position.row, column=position.column)
			elif len(id_to_parse) > 0 and id_to_parse.isdigit():
				raw_sample_id = id_to_parse
				sample = Sample.objects.get(id=raw_sample_id)
				extract = sample.originating_extract(external_extraction_lab)
				self.assign_extract(extract, position.row, position.column, user=user)
			else: # explicit extract_id
				extract = Extract.objects.get(extract_id=id_to_parse)
				self.assign_extract(extract, position.row, position.column, user=user)

		self.rotated = rotate_controls or rotate
		self.save(save_user=user)
		self.clean()

	def single_stranded_from_file(self, spreadsheet_file, user, *, ul_extract_used=None):
		if ul_extract_used is None:
			ul_extract_used = self.protocol.volume_extract_used_standard
		with transaction.atomic():
			headers, data_row_fields = spreadsheet_headers_and_data_row_fields(spreadsheet_file)

			extract_failures = []
			for line in data_row_fields:
				position_str = get_spreadsheet_value(headers, line, 'Position')
				row = position_str[0]
				column = int(position_str[1:])
				extract_id = get_spreadsheet_value(headers, line, 'Extract')

				i5_str = get_spreadsheet_value(headers, line, 'I5')
				i7_str = get_spreadsheet_value(headers, line, 'I7')
				if not i5_str.endswith('ss'):
					i5_str += 'ss'
				i5 = P5_Index.objects.get(label=i5_str)
				i7 = P7_Index.objects.get(label=i7_str)

				# if control elements already exist, respect them
				try:
					layout_element = LibraryBatchLayout.objects.get(library_batch=self, row=row, column=column)
				except LibraryBatchLayout.DoesNotExist:
					layout_element = None
				if layout_element and layout_element.control_type is not None:
					control_type = layout_element.control_type
					extract = layout_element.extract

				elif extract_id.startswith('control'): # expect control_extract_1_Crowd.38 format
					raise NotImplementedError()
					control_type = control_from_name_string(extract_id)
					extract = None
				elif len(extract_id) > 0:
					control_type = None
					try:
						extract = Extract.objects.get(extract_id=extract_id)
					except Extract.DoesNotExist as e:
						print(f'{position_str} {extract_id} not found')
						extract_failures.append(extract_id)
				else: # new extract, identified by sample
					sample_id = get_spreadsheet_value(headers, line, 'Sample') # sample primary key, not Reich Lab ID
					skeletal_code = get_spreadsheet_value(headers, line, 'Skeletal_Code')
					extraction_lab = get_spreadsheet_value(headers, line, 'Lab')

					control_type = None
					sample = Sample.objects.get(id=sample_id, skeletal_code=skeletal_code)
					extract = sample.originating_extract(extraction_lab)
				try:
					layout_element = self.assign_extract(extract, row, column, control_type, user)
				except ValueError as e:
					extract_failures.append(str(e))
				create_library_from_extract(layout_element, user, i5=i5, i7=i7, ul_extract_used=ul_extract_used)
			if len(extract_failures) > 0:
				raise ValueError('\n'.join(extract_failures))
			self.status = self.IN_PROGRESS
			self.clean()
			self.save(save_user=user)
			
	def qpcr_ds(self):
		try:
			control_positive_layout_element = self.layout_elements().get(control_type__control_type=LIBRARY_POSITIVE)
			return get_value(control_positive_layout_element, 'library', 'qpcr_ds', default=None)
		except (LibraryBatchLayout.DoesNotExist, LibraryBatchLayout.MultipleObjectsReturned):
			return None
	
def validate_index_dna_sequence(sequence):
	valid_bases = 'ACGT'
	for base in sequence:
		if base not in valid_bases:
			raise ValidationError(
				_('%(base)s is not a valid DNA base'),
				params={'base': base},
			)
		
def validate_barcode_dna_sequence(sequence):
	barcodes = sequence.split(':')
	for barcode in barcodes:
		if len(barcode) > 0:
			validate_index_dna_sequence(sequence)
		else:
			raise ValidationError(_('%(sequence)s contains empty barcode'), params={'sequence': sequence})

REVERSE_COMPLEMENT_MAP = {
	'A': 'T',
	'T': 'A',
	'C': 'G',
	'G': 'C'
	}
def reverse_complement(sequence):
	result = ''
	for char in sequence[::-1]:
		result += REVERSE_COMPLEMENT_MAP[char]
	if len(result) != len(sequence):
		raise ValueError('Length mismatch')
	return result

	
class Barcode(models.Model):
	label = models.CharField(max_length=20, db_index=True)
	sequence = models.CharField(max_length=31, db_index=True, unique=True, validators=[validate_barcode_dna_sequence])
	reich_lab_default = models.BooleanField(default=False)
	
class P5_Index(models.Model):
	label = models.CharField(max_length=10, db_index=True) # cannot be unique because double and single stranded are named with same integers
	label2 = models.CharField(max_length=20, blank=True)
	sequence = models.CharField(max_length=8, db_index=True, unique=True, validators=[validate_index_dna_sequence])
	reich_lab_default = models.BooleanField(default=False)
	
class P7_Index(models.Model):
	label = models.CharField(max_length=10, db_index=True) # cannot be unique because double and single stranded are named with same integers
	label2 = models.CharField(max_length=20, blank=True)
	sequence = models.CharField(max_length=8, db_index=True, unique=True, validators=[validate_index_dna_sequence])
	reich_lab_default = models.BooleanField(default=False)
	
class Library(Timestamped):
	sample = models.ForeignKey(Sample, on_delete=models.PROTECT, null=True)
	extract = models.ForeignKey(Extract, on_delete=models.PROTECT, null=True)
	library_batch = models.ForeignKey(LibraryBatch, on_delete=models.CASCADE, null=True)
	reich_lab_library_id = models.CharField(max_length=50, unique=True, db_index=True)
	reich_lab_library_number = models.PositiveIntegerField(null=True, help_text='Starts at 1 for each extract or sample')
	udg_treatment = models.CharField(max_length=10)
	library_type = models.CharField(max_length=10, blank=True)
	library_prep_lab = models.CharField(max_length=50, blank=True, help_text='Name of lab where library preparation was done')
	ul_extract_used = models.FloatField(null=True)
	# mg_equivalent_powder_used
	alt_category = models.CharField(max_length=20, blank=True)
	notes = models.TextField(blank=True)
	assessment = models.TextField(blank=True, help_text='Xcontam listed if |Z|>2 standard errors from zero: 0.02-0.05="QUESTIONABLE", >0.05="QUESTIONABLE_CRITICAL" or "FAIL") (mtcontam 97.5th percentile estimates listed if coverage >2: <0.8 is "QUESTIONABLE_CRITICAL", 0.8-0.95 is "QUESTIONABLE", and 0.95-0.98 is recorded but "PASS", gets overriden by ANGSD')
	
	storage = models.ForeignKey(Storage, on_delete=models.PROTECT, null=True)
	plate_id = models.CharField(max_length=12, blank=True, help_text='FluidX rack barcode')
	position = models.CharField(max_length=3, blank=True, help_text='well/tube position in plate/rack')
	fluidx_barcode = models.CharField(max_length=12, null=True, unique=True, help_text='Physical barcode on FluidX tube', validators=[validate_no_whitespace])
	
	nanodrop = models.DecimalField(max_digits=5, decimal_places=2, null=True)
	qpcr_ds = models.DecimalField(max_digits=4, decimal_places=2, null=True, help_text='DS qpcr value')
	qpcr_assay_a_ss = models.DecimalField(max_digits=4, decimal_places=2, null=True, help_text='SS qpcr Assay A')
	qpcr_assay_b_ss = models.DecimalField(max_digits=4, decimal_places=2, null=True, help_text='SS qpcr Assay B')
	assay_a_percent_inhibition = models.FloatField(null=True)
	assay_b_total_molecules = models.BigIntegerField(null=True)
	
	# single stranded libraries have indices directly assigned
	p5_index = models.ForeignKey(P5_Index, on_delete=models.PROTECT, null=True)
	p7_index = models.ForeignKey(P7_Index, on_delete=models.PROTECT, null=True)
	# double stranded libraries have barcodes, and indices applied at capture
	p5_barcode = models.ForeignKey(Barcode, on_delete=models.PROTECT, null=True, related_name='p5_barcode')
	p7_barcode = models.ForeignKey(Barcode, on_delete=models.PROTECT, null=True, related_name='p7_barcode')
	
	def clean(self):
		super(Library, self).clean()
		if (self.p5_index is not None or self.p7_index is not None) and (self.p5_barcode is not None or self.p7_barcode is not None):
			raise ValidationError(_('Library cannot have both indices and barcodes. Single-stranded libraries should have only indices, and double-stranded libraries should have only barcodes.'))
		if self.sample and self.extract and self.sample != self.extract.get_sample():
			raise ValidationError(_('Library has sample mismatch'))
		if self.p5_index is None and self.p7_index is None and self.p5_barcode is None and self.p7_barcode is None:
			raise ValidationError(_('Library must have either indices or barcodes'))
		if self.library_type == 'ss' and (self.p5_index is None or self.p7_index is None):
			raise ValidationError(_('single-stranded library is missing indices'))
			
	# barcodes and indices are unique, so we only need to check ids, not DNA sequences
	def barcodes_are_distinct(self, other):
		if self.p5_index and self.p7_index and other.p5_index and other.p7_index:
			return self.p5_index != other.p5_index or self.p7_index != other.p7_index
		elif self.p5_barcode and self.p7_barcode and other.p5_barcode and other.p7_barcode:
			return self.p5_barcode != other.p5_barcode or self.p7_barcode != other.p7_barcode
		# indices on one, barcodes on other
		elif (self.p5_index and self.p7_index and other.p5_barcode and other.p7_barcode) or (other.p5_index and other.p7_index and self.p5_barcode and self.p7_barcode):
			return True
		else:
			raise ValueError(f'Expecting either 2 indices or 2 barcodes on both libraries {self.reich_lab_library_id} and {other.reich_lab_library_id}')
			
	def get_sample(self):
		if self.sample:
			return self.sample
		elif self.extract:
			return self.extract.get_sample()
		return None

	def get_control_type(self):
		# this fails if there is no layout object
		layout_element = LibraryBatchLayout.objects.get(library=self)
		return layout_element.control_type

	def is_control(self):
		try: # look in layout element first
			layout_element = LibraryBatchLayout.objects.get(library=self)
			return layout_element.control_type is not None
		except LibraryBatchLayout.DoesNotExist:
			# for batches that have not been loaded yet, try to infer control from library id
			sample = self.get_sample()
			if sample is not None:
				return sample.is_control()
			library_id = self.reich_lab_library_id
			if library_id.startswith('control') or library_id.startswith('Contl.') or library_id == 'capture_positive_ds':
				return True
			raise NotImplementedError('Unexpected unknown library control state')

	# compute the amount of powder used to generate this library
	def powder_equivalent(self):
		extract_powder = None
		try:
			extract_layout = ExtractionBatchLayout.objects.exclude(extract=None).get(extract=self.extract)
			if extract_layout.powder_used_mg is not None and extract_layout.powder_used_mg > 0:
				extract_powder = extract_layout.powder_used_mg
		except ExtractionBatchLayout.DoesNotExist:
			extract_layout = None
		if extract_powder is None: # no direct powder used for extract, infer through lysate. New samples will be in this case. 
			if extract_layout:
				lysis_used = get_value(extract_layout, 'lysate_volume_used', default=None)
			else:
				lysis_used = get_value(self, 'extract', 'lysis_volume_extracted', default=None)
			try:
				lysate_layout = LysateBatchLayout.objects.exclude(lysate=None).get(lysate=get_value(self.extract, 'lysate', default=None))
				powder_for_lysate = get_value(lysate_layout, 'powder_used_mg', default=None)
			except LysateBatchLayout.DoesNotExist:
				powder_for_lysate = get_value(self, 'extract', 'lysate', 'powder_used_mg', default=None)
			try:
				extract_powder = powder_for_lysate * lysis_used / get_value(self, 'extract', 'lysate', 'total_volume_produced', default=lysis_used)
			except (ZeroDivisionError, TypeError):
				extract_powder = None
		
		library_layout = LibraryBatchLayout.objects.get(library=self)
		try:
			return extract_powder * library_layout.ul_extract_used / self.extract.extract_batch.protocol.final_extract_volume
		except TypeError:
			return None
		
	def get_ul_extract_used(self):
		return get_value(self.librarybatchlayout, 'ul_extract_used', default=None)
	
# extract -> library
class LibraryBatchLayout(TimestampedWellPosition):
	library_batch = models.ForeignKey(LibraryBatch, on_delete=models.CASCADE, null=True)
	extract = models.ForeignKey(Extract, on_delete=models.CASCADE, null=True)
	control_type = models.ForeignKey(ControlType, on_delete=models.PROTECT, null=True)
	ul_extract_used = models.FloatField(null=True) # populated from library protocol, needs to done after layout elements are created
	notes = models.TextField(blank=True)
	library = models.OneToOneField(Library, on_delete=models.SET_NULL, null=True, help_text='library created from extract')
	
	@staticmethod
	def spreadsheet_header(cumulative=False):
		headers = ['well_position-',
			'reich_lab_library_id-',
			'ul_extract_used',
			'p5_index',
			'p7_index',
			'p5_barcode',
			'p7_barcode',
			'nanodrop',
			'qpcr_ds',
			'qpcr_assay_a_ss',
			'qpcr_assay_b_ss',
			'assay_a_percent_inhibition',
			'assay_b_total_molecules',
			'plate_id',
			'fluidx_barcode',
			'notes',
			#'storage_location',
			]
		if cumulative:
			headers += ExtractionBatchLayout.spreadsheet_header(cumulative)
		return headers
		
	def to_spreadsheet_row(self, cumulative=False):
		values = [ str(self),
			get_value(self.library, 'reich_lab_library_id'),
			get_value(self, 'ul_extract_used'),
			get_value(self.library, 'p5_index', 'label'),
			get_value(self.library, 'p7_index', 'label'),
			get_value(self.library, 'p5_barcode', 'label'),
			get_value(self.library, 'p7_barcode', 'label'),
			get_value(self.library, 'nanodrop'),
			get_value(self.library, 'qpcr_ds'),
			get_value(self.library, 'qpcr_assay_a_ss'),
			get_value(self.library, 'qpcr_assay_b_ss'),
			get_value(self.library, 'assay_a_percent_inhibition'),
			get_value(self.library, 'assay_b_total_molecules'),
			get_value(self.library, 'plate_id'),
			get_value(self.library, 'fluidx_barcode'),
			get_value(self.library, 'notes')
			]
		if cumulative:
			additional_values = None
			if self.extract:
				try:
					extraction_layout_element = ExtractionBatchLayout.objects.get(extract=self.extract)
					additional_values = extraction_layout_element.to_spreadsheet_row(cumulative)
				except ExtractionBatchLayout.DoesNotExist:
					pass
			if additional_values is None:
				additional_values = empty_values(ExtractionBatchLayout.spreadsheet_header(cumulative))
			values += additional_values
		return values
		
	def from_spreadsheet_row(self, headers, arg_array, user):
		reich_lab_library_id = get_spreadsheet_value(headers, arg_array, 'reich_lab_library_id-')
		if self.library.reich_lab_library_id != reich_lab_library_id:
			raise ValueError(f'reich_lab_library_id mismatch {self.library.reich_lab_library_id} {reich_lab_library_id}')
		library = self.library
		# ul_extract_used is stored on the layout element and mirrored to the library; spreadsheets without the column leave both unchanged
		if 'ul_extract_used' in headers:
			ul_extract_used = value_convert_or_none(arg_array[headers.index('ul_extract_used')], float)
			self.ul_extract_used = ul_extract_used
			library.ul_extract_used = ul_extract_used
			self.save(save_user=user)
		try:
			p5_str = arg_array[headers.index('p5_index')]
			if not p5_str.endswith('ss'):
				p5_str += 'ss'
			library.p5_index = P5_Index.objects.get(label=p5_str)
		except P5_Index.DoesNotExist:
			library.p5_index = None
		try:
			library.p7_index = P7_Index.objects.get(label=arg_array[headers.index('p7_index')])
		except P7_Index.DoesNotExist:
			library.p7_index = None
		try:
			library.p5_barcode = Barcode.objects.get(label=arg_array[headers.index('p5_barcode')])
		except Barcode.DoesNotExist:
			library.p5_barcode = None
		try:
			library.p7_barcode = Barcode.objects.get(label=arg_array[headers.index('p7_barcode')])
		except Barcode.DoesNotExist:
			library.p7_barcode = None

		library.nanodrop = value_convert_or_none(arg_array[headers.index('nanodrop')], float)
		library.qpcr_ds = value_convert_or_none(arg_array[headers.index('qpcr_ds')], decimal.Decimal)
		library.qpcr_assay_a_ss = value_convert_or_none(arg_array[headers.index('qpcr_assay_a_ss')], decimal.Decimal)
		library.qpcr_assay_b_ss = value_convert_or_none(arg_array[headers.index('qpcr_assay_b_ss')], decimal.Decimal)
		library.assay_a_percent_inhibition = value_convert_or_none(arg_array[headers.index('assay_a_percent_inhibition')], float)
		library.assay_b_total_molecules = value_convert_or_none(arg_array[headers.index('assay_b_total_molecules')], int)
		library.plate_id = arg_array[headers.index('plate_id')]
		library.fluidx_barcode = fluidx_noread_filter(arg_array[headers.index('fluidx_barcode')].strip())
		library.notes = arg_array[headers.index('notes')]
		library.save(save_user=user)
		
	def destroy_control(self, user):
		if self.control_type is not None:
			if self.extract is not None:
				raise NotImplementedError('Not expecting to destroy_control for LibraryBatch layouts')
		
@receiver(pre_delete, sender=LibraryBatchLayout, dispatch_uid='librarybatchlayout_delete_signal')
def delete_dependent_library(sender, instance, using, **kwargs):
	if instance.library:
		instance.library.delete()
	
class CaptureProtocol(Timestamped):
	name = models.CharField(max_length=150, unique=True, validators=[validate_no_whitespace, validate_no_underscore])
	start_date = models.DateField(null=True)
	end_date = models.DateField(null=True)
	description = models.TextField(blank=True)
	manuscript_summary = models.TextField(blank=True, help_text='Enrichment method summary for manuscripts')
	protocol_reference = models.TextField(blank=True)
	active = models.BooleanField(default=True)
	
class SequencingPlatform(Timestamped):
	platform = models.CharField(max_length=20)
	note = models.TextField(blank=True)
	location = models.CharField(max_length=50, blank=True, help_text='location of sequencing platform')
	
	active = models.BooleanField(default=True)
	
	def __str__(self):
		return f'{self.platform}'
		
class CaptureOrShotgunPlate(Timestamped):
	name = models.CharField(max_length=50, help_text='Usually ends with _TW or _RW')
	enrichment_type = models.CharField(max_length=20, blank=True)
	protocol = models.ForeignKey(CaptureProtocol, on_delete=models.PROTECT, null=True)
	technician = models.CharField(max_length=10, blank=True)
	technician_fk = models.ForeignKey(WetLabStaff, on_delete=models.SET_NULL, null=True)
	date = models.DateField(null=True)
	robot = models.CharField(max_length=50, blank=True)
	hyb_wash_temps = models.CharField(max_length=50, blank=True)
	reagent_batch = models.PositiveSmallIntegerField(null=True, help_text='Twist batch or bait batch number')
	tip_batch = models.CharField(max_length=50, blank=True)
	notes = models.TextField(blank=True)
	
	p5_index_start = models.PositiveSmallIntegerField(null=True, validators=[MinValueValidator(1), MaxValueValidator(47), validate_odd], help_text='Must be odd in [1, 48]')# TODO revisit this for single stranded
	
	needs_sequencing = models.BooleanField(default=True, help_text='True for new plates. False for plates sequenced before website switchover or if wells are manually assigned to sequencing runs.')
	
	OPEN = 0
	IN_PROGRESS = 100
	CLOSED = 200
	STOP = 1000
	CAPTURE_BATCH_STATES = (
		(OPEN, 'Open'),
		(IN_PROGRESS, 'In Progress'),
		(CLOSED, 'Closed'),
		(STOP, 'Stop')
	)
	status = models.SmallIntegerField(default = OPEN, choices=CAPTURE_BATCH_STATES)
	
	# return string representing status. For templates
	def get_status(self):
		for state_int, state_name in self.CAPTURE_BATCH_STATES:
			if state_int == self.status:
				return state_name
		raise ValueError(f'No capture/raw batch status {self.status}')
	
	def layout_elements(self):
		return CaptureLayout.objects.filter(capture_batch=self).exclude(capture_batch=None).order_by('row', 'column', 'library__sample__reich_lab_id')
	
	def assign_indices(self, user):
		for layout_element in CaptureLayout.objects.filter(capture_batch=self):
			int_position = reverse_plate_location_coordinate(layout_element.row, layout_element.column)
			# indices are only assigned if the library has none
			if layout_element.library is None or (layout_element.library.p5_index is None and layout_element.library.p7_index is None):
				# double-stranded
				p5_int, p7_int = indices_for_location(int_position, self.p5_index_start)
				print(f'indices {p5_int} {p7_int}')
				p5 = P5_Index.objects.get(label=str(p5_int))
				p7 = P7_Index.objects.get(label=str(p7_int))
				layout_element.p5_index = p5
				layout_element.p7_index = p7
				layout_element.save(save_user=user)
			
	def check_library_inputs(self):
		combinations = {}
		for layout_element in CaptureLayout.objects.filter(capture_batch=self):
			# TODO fix barcodes for capture positive and PCR negative
			if layout_element.library:
				s = f'{layout_element.library.p5_barcode}_{layout_element.library.p7_barcode}'
				if s in combinations:
					raise ValueError(f'duplicate barcodes {s} in {self.name}. Existing is {combinations[s]}. Current id is {layout_element.id}.')
				
				if layout_element.library:
					combinations[s] = layout_element.library.reich_lab_library_id
				else:
					combinations[s] = layout_element.control_type.control_type
			
	def restrict_layout_elements(self, layout_ids, user):
		to_clear = CaptureLayout.objects.filter(capture_batch=self).exclude(id__in=layout_ids).exclude(control_type__isnull=False)
		to_clear.delete()
		
	# check libraries in a well position for barcode conflicts
	def well_barcode_check(self):
		layout_element_queryset = CaptureLayout.objects.filter(capture_batch=self)
		barcode_errors = []
		for i in range(PLATE_WELL_COUNT):
			row, column = plate_location(i)
			at_this_location = layout_element_queryset.filter(row=row, column=column)
			for x in at_this_location:
				for y in at_this_location:
					if x.library != y.library and not x.library.barcodes_are_distinct(y.library):
						barcode_errors.append(ValidationError(_('Barcode duplication'), code='barcode_duplicate'))
		if len(barcode_errors) > 0:
			raise ValidationError(barcode_errors)
			
	def clean(self):
		super(CaptureOrShotgunPlate, self).clean()
		if self.status == self.CLOSED:
			if self.date is None:
				raise ValidationError(_('Closed plate needs date'))
			for element in self.layout_elements():
				element.clean()
		self.well_barcode_check()
		
	def from_spreadsheet(self, spreadsheet, user):
		layout_elements = CaptureLayout.objects.filter(capture_batch=self)
		headers, data_rows = spreadsheet_headers_and_data_rows(spreadsheet)
		
		for line in data_rows:
			fields = re.split('\t', line)
			
			well_position = get_spreadsheet_value(headers, fields, 'well_position-')
			temp = TimestampedWellPosition()
			temp.set_position(well_position)
			library_id = get_spreadsheet_value(headers, fields, 'library_id-')
			
			try:
				layout_element = layout_elements.get(column=temp.column, row=temp.row, library__reich_lab_library_id=library_id)
			except (CaptureLayout.DoesNotExist, AttributeError) as e:
				print(f'cannot find layout element {temp.row}{temp.column} {library_id}, trying without library id')
				layout_element = layout_elements.get(column=temp.column, row=temp.row) # PCR Negative, for example
			layout_element.from_spreadsheet_row(headers, fields, user)
	
	def create_sequencing_run(self, sequencing_run_name, user):
		sequencing_run, created = SequencingRun.objects.get_or_create(name=sequencing_run_name)
		if not created:
			raise ValueError(f'SequencingRun {sequencing_run_name} already exists')
		sequencing_run.assign_captures([self.id], user)
		return sequencing_run
		
	def add_library(self, library_str_id, row, column, user, **kwargs):
		non_control_library = kwargs.get('non_control_library', False)
		
		control_type = None
		library_to_add = None
		if library_str_id == PCR_NEGATIVE:
			control_type = ControlType.objects.get(control_type=library_str_id)
		elif library_str_id == CAPTURE_POSITIVE or library_str_id == CAPTURE_POSITIVE_LIBRARY_NAME_DS:
			# TODO this assumes double-stranded
			control_type = ControlType.objects.get(control_type=CAPTURE_POSITIVE)
			library_to_add = Library.objects.get(reich_lab_library_id=CAPTURE_POSITIVE_LIBRARY_NAME_DS)
		else:
			library_to_add = Library.objects.get(reich_lab_library_id=library_str_id)
			if not non_control_library:
				control_type = library_to_add.get_control_type()
		try:
			layout_element = CaptureLayout.objects.get(capture_batch=self, library=library_to_add, row=row, column=column, control_type=control_type)
		except CaptureLayout.DoesNotExist:
			layout_element = CaptureLayout(capture_batch=self, library=library_to_add, row=row, column=column, control_type=control_type)
			layout_element.save(save_user=user)
		return layout_element
		
	# Shotgun plates do not have capture positive TODO
	def assign_capture_positive_or_pcr_negative(self, is_shotgun=False):
		raise NotImplementedError # needs control layout to toggle between capture positive and PCR negative

	# if all contents of this batch have been assigned for sequencing, then set needs_sequencing to false
	def needs_sequencing_assessment(self, print_all=False):
		needs_sequencing_local = False
		for layout_element in self.layout_elements():
			if SequencedLibrary.objects.filter(indexed_library=layout_element).count() == 0:
				needs_sequencing_local = True
				if print_all:
					print('\t'.join([str(layout_element.id), str(layout_element), get_value(layout_element, "library", "reich_lab_library_id"), get_value(layout_element, "capture_batch", "protocol", "name")]))
				else:
					break
		if self.needs_sequencing != needs_sequencing_local:
			self.needs_sequencing = needs_sequencing_local
			self.save()
		return self.needs_sequencing
	
	def blob_spreadsheet(self, spreadsheet, user):
		headers, data_row_fields = spreadsheet_headers_and_data_row_fields(spreadsheet)
		for line in data_row_fields:
			library_str = get_spreadsheet_value(headers, line, 'Library')
			position_str = get_spreadsheet_value(headers, line, 'Position')
			print(f'{library_str} {position_str}')
			position = TimestampedWellPosition()
			position.set_position(position_str)
			self.add_library(library_str, position.row, position.column, user)

	# single-stranded libraries already have indices assigned
	def requires_p5_index_start(self):
		for layout_element in self.layout_elements():
			if layout_element.control_type == None and get_value(layout_element, 'library', 'library_batch', 'protocol', 'library_type') == 'ds' and (layout_element.p5_index is None or layout_element.p7_index is None):
				return True
		return False # single stranded or empty or double-stranded indices are assigned
	
# library -> indices added
class CaptureLayout(TimestampedWellPosition):
	capture_batch = models.ForeignKey(CaptureOrShotgunPlate, on_delete=models.CASCADE) # we don't need to account for lost library
	library = models.ForeignKey(Library, on_delete=models.CASCADE, null=True)
	control_type = models.ForeignKey(ControlType, on_delete=models.PROTECT, null=True)
	notes = models.TextField(blank=True)
	p5_index = models.ForeignKey(P5_Index, on_delete=models.PROTECT, null=True)
	p7_index = models.ForeignKey(P7_Index, on_delete=models.PROTECT, null=True)
	
	nanodrop = models.DecimalField(max_digits=5, decimal_places=2, null=True)
	
	def clean(self):
		super(CaptureLayout, self).clean()
		if self.library:
			has_library_indices = self.library.p5_index is not None and self.library.p7_index is not None
			has_capture_indices = self.p5_index is not None and self.p7_index is not None
			
			exactly_one_index_pair = has_library_indices ^ has_capture_indices
			
			if not exactly_one_index_pair:
				raise ValidationError(_('Captured library should have exactly one pair of indices between capture and library %(location)s %(library)s %(p5_index_capture)s %(p7_index_capture)s  %(p5_index_library)s %(p7_index_library)s'), 
							params={'p5_index_capture': self.p5_index,
									'p7_index_capture': self.p7_index,
									'p5_index_library': self.library.p5_index,
									'p7_index_library': self.library.p7_index,
									'location': str(self),
									'library': str(self.library.reich_lab_library_id)
					})
		elif self.control_type is None:
			raise ValidationError(_('Should have either library or control'))

	# return the index either from capture, or from library if there
	def _get_index(self, index_str):
		if hasattr(self, index_str):
			index = getattr(self, index_str)
			if index is not None:
				return index
		if hasattr(self.library, index_str):
			return getattr(self.library, index_str)
		return None

	def get_i5(self):
		return self._get_index('p5_index')

	def get_i7(self):
		return self._get_index('p7_index')
						
	@staticmethod
	def spreadsheet_header(no_dashes=False, cumulative=False):
		header = ['well_position-',
			'library_id-',
			'nanodrop',
			'library_batch-',
			'well_position_library_batch-'
			'plate_id-',
			'experiment-',
			'p5_index_label-',
			'p5_index-',
			'p7_index_label-',
			'p7_index-',
			'p5_barcode_label-',
			'p5_barcode-',
			'p7_barcode_label-',
			'p7_barcode-',
			'udg_treatment-',
			'library_type-']
		if cumulative:
			header += LibraryBatchLayout.spreadsheet_header(cumulative)
		if no_dashes:
			return [x.rstrip('-') for x in header]
		else:
			return header
		
	def to_spreadsheet_row(self, cumulative=False):
		# until historical elements are backfilled, need to fill unlinked elements with blanks
		if self.p5_index: # DS
			p5_index_label = self.p5_index.label
			p5_index_sequence = self.p5_index.sequence
		else: # SS or index-only library
			p5_index_label = get_value(self.library, 'p5_index', 'label')
			p5_index_sequence = get_value(self.library, 'p5_index', 'sequence')
			
		if self.p7_index: # DS
			p7_index_label = self.p7_index.label
			p7_index_sequence = self.p7_index.sequence
		else: # SS or index-only library
			p7_index_label = get_value(self.library, 'p7_index', 'label')
			p7_index_sequence = get_value(self.library, 'p7_index', 'sequence')
		
		library_batch = ''
		well_position_library_batch = ''
		p5_barcode_label = ''
		p5_barcode_sequence = ''
		p7_barcode_label = ''
		p7_barcode_sequence = ''
		if self.library:
			identifier = self.library.reich_lab_library_id
			
			p5_barcode_label = get_value(self.library.p5_barcode, 'label')
			p5_barcode_sequence = get_value(self.library.p5_barcode, 'sequence')
			p7_barcode_label = get_value(self.library.p7_barcode, 'label')
			p7_barcode_sequence = get_value(self.library.p7_barcode, 'sequence')
			
			if self.library.library_batch:
				library_batch = self.library.library_batch.name
				library_layout_element = LibraryBatchLayout.objects.filter(library_batch__name=library_batch).get(library=self.library)
				well_position_library_batch = str(library_layout_element)
			else:
				library_batch = ''
				well_position_library_batch = ''
		else:
			identifier = self.control_type.control_type
			
		if self.library:
			udg = self.library.udg_treatment
			library_type = self.library.library_type
		else:
			udg = 'control'
			library_type = 'control'
			
		line = [str(self),
				identifier,
				self.nanodrop,
				library_batch,
				well_position_library_batch,
				get_value(self, 'capture_batch', 'protocol', 'name'),
				p5_index_label,
				p5_index_sequence,
				p7_index_label,
				p7_index_sequence,
				p5_barcode_label,
				p5_barcode_sequence,
				p7_barcode_label,
				p7_barcode_sequence,
				udg,
				library_type,
				]
		if cumulative:
			try:
				library_layout_element = LibraryBatchLayout.objects.filter(library_batch__name=library_batch).get(library=self.library)
				line += library_layout_element.to_spreadsheet_row(cumulative)
			except LibraryBatchLayout.DoesNotExist: # controls with no library
				line += empty_values(LibraryBatchLayout.spreadsheet_header(cumulative))
				
		return line
		
	def from_spreadsheet_row(self, headers, arg_array, user):
		reich_lab_library_id = get_spreadsheet_value(headers, arg_array, 'library_id-')
		if self.library and self.library.reich_lab_library_id != reich_lab_library_id:
			raise ValueError(f'reich_lab_library_id mismatch {self.library.reich_lab_library_id} {reich_lab_library_id}')
		library = self.library
		self.nanodrop = float(arg_array[headers.index('nanodrop')])
		self.save(save_user=user)
		
class SequencingRun(Timestamped):
	name = models.CharField(max_length=50, unique=True, db_index=True)
	technician = models.CharField(max_length=10, blank=True, default='')
	technician_fk = models.ForeignKey(WetLabStaff, on_delete=models.SET_NULL, null=True)
	sequencing = models.ForeignKey(SequencingPlatform, on_delete=models.SET_NULL, null=True)
	notes = models.TextField(blank=True, default='')
	
	read_length = models.CharField(max_length=20, blank=True)
	lanes_estimated = models.FloatField(null=True)
	lanes_sequenced = models.PositiveSmallIntegerField(null=True, help_text='number of lanes for HISeqs or number of runs for Miseq and NextSeq')
	
	date_pooled = models.DateField(null=True, help_text='When date is set, captures can no longer be assigned.')
	date_ready_for_sequencing = models.DateField(null=True)
	date_submitted_for_sequencing = models.DateField(null=True)
	date_data_available = models.DateField(null=True)
	date_analysis_started = models.DateField(null=True)
	date_analysis_complete = models.DateField(null=True)
	date_ready_for_pulldown = models.DateField(null=True)
	date_pulldown_complete = models.DateField(null=True)
	reich_lab_release_version = models.CharField(max_length=20, blank=True) # proxy for ESS loaded
	
	indexed_libraries = models.ManyToManyField(CaptureLayout, through='SequencedLibrary')
	captures = models.ManyToManyField(CaptureOrShotgunPlate) # for marking whether captures have been sequenced
	
	def assign_captures(self, capture_ids, user):
		# remove captures that are not in list
		for capture in self.captures.all():
			if capture.id not in capture_ids:
				self.captures.remove(capture)
				for element_to_remove in CaptureLayout.objects.filter(capture_batch__id=capture.id):
					try:
						sequenced_library = SequencedLibrary.objects.get(indexed_library=element_to_remove, sequencing_run=self)
						sequenced_library.delete()
					except SequencedLibrary.DoesNotExist:
						pass
		# add captures in list
		for capture_id in capture_ids:
			capture = CaptureOrShotgunPlate.objects.get(id=capture_id)
			self.captures.add(capture)
			for element_to_add in CaptureLayout.objects.filter(capture_batch=capture):
				self.assign_capture_layout_element(element_to_add, user)

	def assign_capture_layout_element(self, capture_layout_element, user, dnu='', notes=''):
		sequenced_library, created = SequencedLibrary.objects.get_or_create(indexed_library=capture_layout_element, sequencing_run=self)
		sequenced_library.do_not_use = dnu
		sequenced_library.notes = notes
		sequenced_library.save(save_user=user)

	def add_capture_columns(self, capture_id, columns, user):
		capture = CaptureOrShotgunPlate.objects.get(name=capture_id)
		layout_elements = CaptureLayout.objects.filter(capture_batch=capture, column__in=columns)
		for layout_element in layout_elements:
			self.assign_capture_layout_element(layout_element, user)
	
	blob_headers = ['position', 'library', 'batch']
	def add_capture_libraries(self, f, user):
		with transaction.atomic():
			for sample_row in spreadsheet_pass(f):
				entry = sample_row.spreadsheet_row_to_obj()
				candidates = CaptureLayout.objects.all()
				if entry.library == PCR_NEGATIVE:
					candidates = CaptureLayout.objects.filter(control_type__control_type=PCR_NEGATIVE)
				elif len(entry.library) > 0:
					candidates = CaptureLayout.objects.filter(library__reich_lab_library_id=entry.library)
				position = entry.position
				if position is not None and len(position) > 0:
					row = position[0]
					column = int(position[1:])
					candidates = candidates.filter(row=row, column=column)
				batch_str = entry.batch
				if batch_str is not None and len(batch_str) > 0: 
					candidates = candidates.filter(capture_batch=CaptureOrShotgunPlate.objects.get(name=batch_str)) 
				element = candidates.get()
				self.assign_capture_layout_element(element, user)
			self.check_index_barcode_combinations()
		return ''
	
	# only one library type is allowed
	def check_library_type(self):
		for indexed_library in indexed_libraries:
			raise NotImplementedError()
		
	def check_index_barcode_combinations(self):
		combinations = {}
		for sequenced_library in SequencedLibrary.objects.filter(sequencing_run=self):
			layout_element = sequenced_library.indexed_library
			try:
				p5_index = get_value(layout_element, 'get_i5', 'sequence')
				p7_index = get_value(layout_element, 'get_i7', 'sequence')
				p5_barcode = get_value(layout_element, 'library', 'p5_barcode', 'sequence')
				p7_barcode = get_value(layout_element, 'library', 'p7_barcode', 'sequence')
				
				s = f'{p5_index}_{p7_index}_{p5_barcode}_{p7_barcode}'
				this_id = get_value(sequenced_library, 'indexed_library', 'library', 'reich_lab_library_id')
				if s in combinations:
					raise ValidationError(f'duplicate index-barcode_combination {s} {combinations[s]} {this_id}')
				combinations[s] = f'{sequenced_library.id} {this_id}'
			except Exception as e:
				library = layout_element.library.reich_lab_library_id if  layout_element.library else ''
				control = layout_element.control_type.control_type if layout_element.control_type else ''
				print(f'error checking {layout_element} {library} {control}')
				raise e
	
	def to_spreadsheet(self, cumulative=False):
		lines = []
		header = SequencedLibrary.spreadsheet_header(cumulative)
		lines.append(header)
		for sequenced_library in SequencedLibrary.objects.filter(sequencing_run=self, ).order_by('indexed_library__column', 'indexed_library__row', 'indexed_library__capture_batch__protocol__name', 'indexed_library__library__sample__reich_lab_id', 'indexed_library__library__reich_lab_library_id'):
			lines.append(sequenced_library.to_spreadsheet_row(cumulative))
		return lines

	# For the analysis pipeline, a sequencing run needs to know the barcodes and indices used to give hints for demultiplexing
	def i5_indices(self):
		indices = [index.sequence for index in P5_Index.objects.filter(reich_lab_default=True)]

		# indices for this sequencing run
		for sequenced_library in SequencedLibrary.objects.filter(sequencing_run=self):
			sequence = get_value(sequenced_library.indexed_library, 'get_i5', 'sequence', default=None)
			if sequence is not None and sequence not in indices:
				indices.append(sequence)
		return indices

	def i7_indices(self):
		indices = [index.sequence for index in P7_Index.objects.filter(reich_lab_default=True)]

		# indices for this sequencing run
		for sequenced_library in SequencedLibrary.objects.filter(sequencing_run=self):
			sequence = get_value(sequenced_library.indexed_library, 'get_i7', 'sequence', default=None)
			if sequence is not None and sequence not in indices:
				indices.append(sequence)
		return indices

	def barcodes(self):
		barcode_sequences = [barcode.sequence for barcode in Barcode.objects.filter(reich_lab_default=True)]

		for sequenced_library in SequencedLibrary.objects.filter(sequencing_run=self):
			p5_barcode_sequence = get_value(sequenced_library.indexed_library, 'library', 'p5_barcode', 'sequence', default=None)
			if p5_barcode_sequence is not None and p5_barcode_sequence not in barcode_sequences:
				barcode_sequences.append(p5_barcode_sequence)

			p7_barcode_sequence = get_value(sequenced_library.indexed_library, 'library', 'p7_barcode', 'sequence', default=None)
			if p7_barcode_sequence is not None and p7_barcode_sequence not in barcode_sequences:
				barcode_sequences.append(p7_barcode_sequence)
		return barcode_sequences


class SequencedLibrary(Timestamped):
	indexed_library = models.ForeignKey(CaptureLayout, on_delete=models.CASCADE)
	sequencing_run = models.ForeignKey(SequencingRun, on_delete=models.CASCADE)

	do_not_use = models.TextField(blank=True)
	notes = models.TextField(blank=True)

	class Meta:
		unique_together = ['indexed_library', 'sequencing_run']

	@staticmethod
	def spreadsheet_header(no_dashes=False, cumulative=False):
		header = CaptureLayout.spreadsheet_header(False, cumulative)
		# add new fields to the right or capture layout fields to preserve
		header += [
			'do_not_use',
			'notes']

		if no_dashes:
			return [x.rstrip('-') for x in header]
		else:
			return header

	def to_spreadsheet_row(self, cumulative=False):
		if self.indexed_library.library:
			library_id = self.indexed_library.library.reich_lab_library_id
		elif self.indexed_library.control_type:
			library_id = self.indexed_library.control_type.control_type
		else:
			raise NotImplementedError()

		line = self.indexed_library.to_spreadsheet_row(cumulative)
		line += [
			self.do_not_use,
			self.notes]
		return line

	def from_spreadsheet_row(self, headers, arg_array, user):
		raise NotImplementedError()
		reich_lab_library_id = get_spreadsheet_value(headers, arg_array, 'library_id-')
		if self.indexed_library.library and self.indexed_library.library.reich_lab_library_id != reich_lab_library_id:
			raise ValueError(f'reich_lab_library_id mismatch {self.indexed_library.library.reich_lab_library_id} {reich_lab_library_id}')
		sequencing_run_name = get_spreadsheet_value(headers, arg_array, 'sequencing_run-')
		if sequencing_run.name != sequencing_run_name:
			raise ValueError(f'sequencing run name mismatch {sequencing_run.name} {sequencing_run_name}')
		self.do_not_use = arg_array[headers.index('do_not_use')]
		self.notes = arg_array[headers.index('notes')]
		self.save(save_user=user)
	
class RadiocarbonShipment(Timestamped):
	ship_id = models.CharField(max_length=20, db_index=True, unique=True)
	ship_date = models.DateField(null=True)
	analysis_lab = models.CharField(max_length=50, blank=True)
	
class RadiocarbonCalibration(Timestamped):
	program = models.CharField(max_length=30, blank=True)
	version = models.CharField(max_length=30, blank=True)
	curve = models.CharField(max_length=30, blank=True)
	
class RadiocarbonDatingInvoice(Timestamped):
	invoice_number = models.CharField(max_length=20, db_index=True, unique=True)
	company_name = models.CharField(max_length=50, blank=True)
	billing_period = models.CharField(max_length=50, blank=True)
	billing_date = models.DateField(null=True)
	item_description = models.TextField(blank=True)
	number_of_samples = models.PositiveSmallIntegerField(null=True)
	total_charge = models.DecimalField(max_digits=9, decimal_places=2, null=True)
	note = models.TextField(blank=True)
	
class RadiocarbonDatedSample(Timestamped):
	sample = models.ForeignKey(Sample, on_delete=models.PROTECT, null=True)
	archaeological_assemblage = models.ForeignKey(ArchaeologicalAssemblage, on_delete=models.PROTECT, null=True)
	radiocarbon_shipment = models.ForeignKey(RadiocarbonShipment, on_delete=models.PROTECT, null=True)
	calibration = models.ForeignKey(RadiocarbonCalibration, on_delete=models.PROTECT, null=True)
	first_publication = models.ForeignKey(Publication, on_delete=models.PROTECT, null=True)
	notes = models.TextField(blank=True)
	material = models.CharField(max_length=50, blank=True)
	fraction_modern = models.FloatField(null=True)
	fraction_modern_plus_minus = models.FloatField(null=True)
	d14c_per_mille = models.FloatField(null=True)
	d14c_per_mille_plus_minus = models.FloatField(null=True)
	age_14c_bp = models.FloatField(null=True)
	age_14c_bp_plus_minus = models.FloatField(null=True)
	delta13c_per_mille = models.FloatField(null=True)
	delta15n_per_mille = models.FloatField(null=True)
	percent_carbon = models.FloatField(null=True)
	percent_nitrogen = models.FloatField(null=True)
	carbon_to_nitrogen_ratio = models.FloatField(null=True)
	run_date = models.DateField(null=True)
	lab_code = models.CharField(max_length=50, blank=True)
	oxcal_mu = models.FloatField(null=True)
	oxcal_sigma = models.FloatField(null=True)
	cal_from = models.IntegerField(null=True)
	cal_to = models.IntegerField(null=True)
	correction_applied = models.BooleanField(default=False)
	correction_note = models.TextField(blank=True)
	payment_lab = models.CharField(max_length=50, blank=True)
	invoice = models.ForeignKey(RadiocarbonDatingInvoice, on_delete=models.PROTECT, null=True)
	skeletal_element_sent = models.CharField(max_length=50, blank=True)
	sample_grams = models.FloatField(null=True)
	material_returned = models.TextField(blank=True)
	method = models.CharField(max_length=20, blank=True)

	def clean(self):
		if sample is None and assemblage is None:
			raise ValidationError(_('Radiocarbon needs either sample or assemblage'))
	
class DistributionsShipment(Timestamped):
	collaborator = models.ForeignKey(Collaborator, on_delete=models.PROTECT)
	date = models.DateField(null=True, help_text='Distribution shipment date')
	shipment_method = models.CharField(max_length=20, blank=True, help_text='Shipment method used to send samples: FedEx, USPS, hand carried')
	shipment_tracking_number = models.CharField(max_length=30, blank=True, help_text='Courier package tracking number')
	shipment_notes = models.TextField(help_text='Any notes associated with the distribution shipment', blank=True)
	delivery_date = models.DateField(help_text='Date distribution shipment was delivered', null=True)
	delivery_notes = models.TextField(help_text='Any notes assoicated with the distribution delivery: person confirming delivery, etc.', blank=True)
	
class DistributionsPowder(Timestamped):
	distribution_shipment = models.ForeignKey(DistributionsShipment, on_delete=models.PROTECT)
	powder_sample = models.ForeignKey(PowderSample, on_delete=models.PROTECT)
	powder_sent_mg = models.FloatField(help_text='Total milligrams of bone powder distributed')
	
class DistributionsLysate(Timestamped):
	distribution_shipment = models.ForeignKey(DistributionsShipment, on_delete=models.PROTECT)
	lysate = models.ForeignKey(Lysate, on_delete=models.PROTECT)
	lysate_sent_ul = models.FloatField(help_text='Total microliters of lysate distributed')
	
class DistributionsExtract(Timestamped):
	distribution_shipment = models.ForeignKey(DistributionsShipment, on_delete=models.PROTECT)
	extract = models.ForeignKey(Extract, on_delete=models.PROTECT)
	extract_sent_ul = models.FloatField(help_text='Total microliters of extract distributed')
	
class Results(Timestamped):
	library_id = models.CharField(max_length=25, db_index=True)
	library_fk = models.ForeignKey(Library, null=True, on_delete=models.SET_NULL)
	mt_capture_plate = models.ForeignKey(CaptureOrShotgunPlate, null=True, on_delete=models.SET_NULL, related_name='results_mt')
	mt_seq_run = models.ForeignKey(SequencingRun, null=True, on_delete=models.SET_NULL, related_name='results_mt')
	shotgun_plate = models.ForeignKey(CaptureOrShotgunPlate, null=True, on_delete=models.SET_NULL, related_name='results_shotgun')
	shotgun_seq_run = models.ForeignKey(SequencingRun, null=True, on_delete=models.SET_NULL, related_name='results_shotgun')
	nuclear_capture_plate = models.ForeignKey(CaptureOrShotgunPlate, null=True, on_delete=models.SET_NULL, related_name='results_nuclear')
	nuclear_seq_run = models.ForeignKey(SequencingRun, null=True, on_delete=models.SET_NULL, related_name='results_nuclear')

# enumeration of assessment categories
class AssessmentCategory(models.Model):
	category = models.TextField(unique=True)
	description = models.TextField(blank=True)
	sort_order = models.SmallIntegerField()
	
# VCF, bam [possibly restricted to 1240k targets], cram, external genotype, etc.
class DataFileType(models.Model):
	name = models.TextField(db_index=True, blank=False, unique=True)
	description = models.TextField(blank=True)

# internally or externally generated data file
class DataFile(Timestamped):
	file_type = models.ForeignKey(DataFileType, on_delete=models.PROTECT)
	path = models.TextField()
	notes = models.TextField(blank=True)
	# TODO file hash
	class Meta:
		unique_together = [['file_type', 'path']]

# For in-lab sequencing, we know the components for files
# This enables construction of library lists, experiments, etc. 
class SequencingComponents(models.Model):
	data_file = models.ForeignKey(DataFile, on_delete=models.PROTECT)
	sequenced_library = models.ForeignKey(SequencedLibrary, on_delete=models.PROTECT)

# DataInstance is a collection of data. 
# External data will start here. 
# A DataInstance will be analyzed to generate a line in David Reich's annotation file
class DataInstance(Timestamped):
	primary_sample = models.ForeignKey(Sample, on_delete=models.PROTECT)
	data_files = models.ManyToManyField(DataFile, through='DataFileAssignment')
	
	libraries = models.TextField(blank=True, help_text='Library list from anno file, experiments unknown. This should be superceded by SequencingComponents with experiment (1240k v. Twist) information.')
	
	def __str__(self):
		file_str = ' '.join([f'({x.data_file.path} [{x.read_group}])' for x in DataFileAssignment.objects.filter(collection=self)])
		return f'{str(self.primary_sample)} {file_str} {self.libraries}'
		
	def compare(self, other):
		# check set inclusion both ways
		in_self_not_other = [] 
		in_other_not_self = []
		
		if other is None or self.primary_sample != other.primary_sample:
			return False, [], [], False
		for assignment in DataFileAssignment.objects.filter(collection=self):
			try:
				DataFileAssignment.objects.get(collection=other, data_file=assignment.data_file, read_group=assignment.read_group)
			except DataFileAssignment.DoesNotExist:
				in_self_not_other.append(assignment)
		for assignment in DataFileAssignment.objects.filter(collection=other):
			try:
				DataFileAssignment.objects.get(collection=self, data_file=assignment.data_file, read_group=assignment.read_group)
			except DataFileAssignment.DoesNotExist:
				in_other_not_self.append(assignment)
		library_match = self.libraries == other.libraries
		equal = len(in_self_not_other) == 0 and len(in_other_not_self) == 0 and library_match
		return equal, in_self_not_other, in_other_not_self, library_match
	
# associate DataFile with a DataInstance collection
class DataFileAssignment(Timestamped):
	data_file = models.ForeignKey(DataFile, on_delete=models.CASCADE)
	collection = models.ForeignKey(DataInstance, on_delete=models.CASCADE)
	read_group = models.TextField(blank=True, help_text='Blank indicates all read groups. Non-blank indicates a single one.')
	# TODO validate that read groups are in file
	class Meta:
		unique_together = [['data_file', 'collection', 'read_group']]
		
	def __str__(self):
		return f'{self.data_file.path}\t{self.read_group}'
		
FILE_TYPE_AUTOSOMAL_BAM = 'autosomal bam'
FILE_TYPE_MT_BAM = 'MT bam'
# return the data instance containing the nuclear and MT bam, with exact read groups. 
# If no read groups are given for a bam, this will not match the bam with read groups, only the bam without read groups. 
# if exact is True, the number of data file assignments must match the number requested. This should be set equality rather than set subset
def data_instance_get(sample, nuclear_bam_path, nuclear_read_groups, mt_bam_path, mt_read_groups, libraries=None, exact=False):
	instances = DataInstance.objects.filter(primary_sample=sample)
	if libraries is not None:
		instances = instances.filter(libraries=libraries)
	assignment_specs = []
	if nuclear_bam_path and len(nuclear_bam_path) > 0:
		if nuclear_read_groups is None or len(nuclear_read_groups) == 0:
			nuclear_read_groups = ['']
		for nuclear_read_group in nuclear_read_groups:
			assignment_specs.append((nuclear_bam_path, FILE_TYPE_AUTOSOMAL_BAM, nuclear_read_group))
	if mt_bam_path and len(mt_bam_path) > 0:
		if mt_read_groups is None or len(mt_read_groups) == 0:
			mt_read_groups = ['']
		for mt_read_group in mt_read_groups:
			assignment_specs.append((mt_bam_path, FILE_TYPE_MT_BAM, mt_read_group))
	assignment_count = len(assignment_specs)
	for path, file_type_name, read_group in assignment_specs:
		instances = instances.filter(
			Exists(
				DataFileAssignment.objects.filter(
					collection_id=OuterRef('pk'),
					data_file__path=path,
					data_file__file_type__name=file_type_name,
					read_group=read_group,
				)
			)
		)
	if exact:
		instances = instances.annotate(
			num_assignments=Count('datafileassignment', distinct=True)
		).filter(num_assignments=assignment_count)
	return instances.get()
	
def data_file_assignments_create(data_instance, bam_path, file_type_str, read_groups, save_user):
	with transaction.atomic():
		try:
			data_file = DataFile.objects.get(path=bam_path, file_type__name=file_type_str)
		except DataFile.DoesNotExist:
			data_file = DataFile()
			data_file.path = bam_path
			data_file.file_type = DataFileType.objects.get(name=file_type_str)
			data_file.save(save_user=save_user)
		if read_groups is None or len(read_groups) == 0:
			read_groups = ['']
		for read_group in read_groups:
			assignment = DataFileAssignment()
			assignment.data_file = data_file
			assignment.collection = data_instance
			assignment.read_group = read_group
			assignment.save(save_user=save_user)

def data_instance_create(sample, nuclear_bam_path, nuclear_read_groups, mt_bam_path, mt_read_groups, libraries, save_user):
	data_instance = DataInstance()
	data_instance.primary_sample = sample
	data_instance.libraries = libraries if libraries else ''
	data_instance.save(save_user=save_user)
	
	if nuclear_bam_path and len(nuclear_bam_path) > 0:
		data_file_assignments_create(data_instance, nuclear_bam_path, FILE_TYPE_AUTOSOMAL_BAM, nuclear_read_groups, save_user)
	if mt_bam_path and len(mt_bam_path) > 0:
		data_file_assignments_create(data_instance, mt_bam_path, FILE_TYPE_MT_BAM, mt_read_groups, save_user)
	
	return data_instance
	

class Project(models.Model):
	name = models.CharField(max_length=100)
	collaborators = models.ManyToManyField(Collaborator)
	samples = models.ManyToManyField(Sample)
	
	analysis_reporting = models.TextField(blank=True)
	notes = models.TextField(blank=True)
