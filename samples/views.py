from django.core.paginator import Paginator
from django.shortcuts import redirect, render, reverse

from django.http import HttpResponse, HttpResponseBadRequest
from django.core.exceptions import ValidationError
from django.utils.http import urlencode

from django.contrib.auth.decorators import login_required, user_passes_test
from django.contrib.auth.mixins import LoginRequiredMixin
from django.contrib.auth.views import logout_then_login

from django.db.models import Q, Count
from django.utils import timezone
from django.views.generic import DetailView
from django.views.generic.edit import FormMixin, CreateView, UpdateView
from django.views.generic.list import ListView

import codecs
import csv
import json
import re
import types
from datetime import datetime, timedelta
from collections import OrderedDict

from samples.pipeline import udg_and_strandedness
from samples.models import Results, Library, Sample, PowderBatch, WetLabStaff, PowderSample, ControlType, ControlSet, ControlLayout, ExtractionProtocol, LysateBatch, SamplePrepQueue, PowderPrepQueue, PLATE_ROWS, LysateBatchLayout, ExtractionBatch, ExtractionBatchLayout, Lysate, LibraryBatch, LibraryBatchLayout, Extract, CaptureOrShotgunPlate, CaptureLayout, Storage, is_active_wetlab, Location, get_sample_by_anyid, SequencingRun
from samples.intake import sample_site_update, sample_site_values, sample_headers, publication_batch_update, publication_headers, publication_sample_assign, publication_sample_assign_headers, lost_lysate_headers, lost_lysate_batch_update, genetic_analysis_headers, genetic_analysis_setup, genetic_analysis_assessment_headers, genetic_analysis_assessment_intake_update
from .anno import genetic_id_anno, genetic_analysis_anno_headers
from .forms import *
from sequencing_run.models import MTAnalysis

from .layout import duplicate_positions_check, update_db_layout,  layout_objects_map_for_rendering, occupied_wells, layout_and_content_lists, PLATE_WELL_COUNT, rotated_name_start_and_end

from samples.sample_photos import photo_list, save_sample_photo, delete_photo

UPDATED = 'Values updated'

# Create your views here.

# Would like to be able to generate <header> <obj[header]> in template, but cannot figure out how
# instead, we construct the corresponding { header: obj[header] } dictionary to achieve this in the view
# then display in template using dict.items
def template_headered_obj(x, headers):
	y = OrderedDict()
	for header in headers:
		y[header] = getattr(x, header)
	return y

def query(request):
	if request.method == 'POST':
		form = IndividualForm(request.POST)
		if form.is_valid():
			individual_id = form.cleaned_data['individual_id']
			
			response = HttpResponse(content_type='text/csv')
			response['Content-Disposition'] = 'attachment; filename="results.csv"'

			writer = csv.writer(response, delimiter='\t')
			writer.writerow(["This will be a query result for {:d}.".format(individual_id), '{:d}'.format(individual_id)])
			return response
		else:
			return HttpResponse("Invalid form")
	else:
		form = IndividualForm()
		return render(request, 'samples/simple_query.html', {'form': form})
	
# input: a library ID (for example: S17806.Y1.E1.L1)
# output: instance ID for David's anno file
#	If there are prior libraries for this individual, this should be the library ID
# 	If this is the first library, this should be the individual (I17806)
def library_id_to_instance(request):
	if request.method == 'POST':
		form = LibraryIDForm(request.POST)
		if form.is_valid():
			library_id = form.cleaned_data['library_id']
			
			response = HttpResponse(content_type='text/csv')
			response['Content-Disposition'] = 'attachment; filename="results.csv"'

			writer = csv.writer(response, delimiter='\t')
			writer.writerow(["This will be a query result for {}.".format(library_id), '{}'.format(library_id)])
			return response
		else:
			return HttpResponse("Invalid form")
	else:
		form = LibraryIDForm()
		return render(request, 'samples/simple_query.html', {'form': form})

def mt_results(library_id, damage_restricted=False):
	results = Results.objects.get(library_id__exact=library_id)
	library = Library.objects.get(reich_lab_library_id = library_id)
	udg, strandedness = udg_and_strandedness(library)
	
	# MTAnalysis
	mt = MTAnalysis.objects.get(parent = results, damage_restricted = damage_restricted)
	return mt

def mt_query(request):
	if request.method == 'POST':
		form = LibraryIDForm(request.POST)
		if form.is_valid():
			library_id = form.cleaned_data['library_id']
			mt = mt_results(library_id)
			
			return render(request, 'samples/library_mt.html', {'form': form, 'mt_results': [mt]})
		else:
			return HttpResponse("Invalid form")
	else:
		form = LibraryIDForm()
		return render(request, 'samples/library_mt.html', {'form': form})
	
def _landing_recent_days(request):
	raw = request.GET.get('days')
	if raw is None or raw == '':
		return 30
	try:
		n = int(raw)
	except (TypeError, ValueError):
		return 30
	return max(1, min(365, n))


def _landing_modifier_labels(*querysets):
	usernames = set()
	for qs in querysets:
		for name in qs.values_list('modified_by', flat=True):
			if name:
				usernames.add(name)
	labels = {u: u for u in usernames}
	if usernames:
		for ws in WetLabStaff.objects.filter(login_user__username__in=usernames).select_related('login_user'):
			if ws.login_user_id:
				labels[ws.login_user.username] = ws.initials()
	return labels


@login_required
def landing(request):
	if not is_active_wetlab(request.user):
		return render(request, 'samples/landing_blank.html', {})
	recent_days = _landing_recent_days(request)
	now = timezone.now()
	cutoff_dt = now - timedelta(days=recent_days)
	cutoff_date = now.date() - timedelta(days=recent_days)

	recent_mod = Q(modification_timestamp__gte=cutoff_dt)
	powder_still_active = Q(status__in=[
		PowderBatch.OPEN, PowderBatch.IN_PROGRESS, PowderBatch.READY_FOR_PLATE,
	]) | Q(status__isnull=True)
	powder_batches_recent = PowderBatch.objects.filter(
		recent_mod | powder_still_active
	).order_by('-modification_timestamp')
	lysate_still_active = Q(status__in=[LysateBatch.OPEN, LysateBatch.IN_PROGRESS])
	lysate_batches_recent = LysateBatch.objects.filter(
		recent_mod | lysate_still_active
	).order_by('-modification_timestamp')
	extraction_still_active = Q(status__in=[ExtractionBatch.OPEN, ExtractionBatch.IN_PROGRESS])
	extraction_batches_recent = ExtractionBatch.objects.filter(
		recent_mod | extraction_still_active
	).order_by('-modification_timestamp')
	library_still_active = Q(status__in=[LibraryBatch.OPEN, LibraryBatch.IN_PROGRESS])
	library_batches_recent = LibraryBatch.objects.filter(
		recent_mod | library_still_active
	).order_by('-modification_timestamp')
	capture_still_active = Q(status__in=[
		CaptureOrShotgunPlate.OPEN, CaptureOrShotgunPlate.IN_PROGRESS,
	])
	capture_batches_recent = CaptureOrShotgunPlate.objects.filter(
		recent_mod | capture_still_active
	).order_by('-modification_timestamp')
	sequencing_runs_recent = SequencingRun.objects.filter(
		recent_mod
	).order_by('-modification_timestamp')

	modifier_labels = _landing_modifier_labels(
		powder_batches_recent,
		lysate_batches_recent,
		extraction_batches_recent,
		library_batches_recent,
		capture_batches_recent,
		sequencing_runs_recent,
	)

	powders_ready_to_plate_count = LysateBatchLayout.objects.filter(
		lysate_batch__isnull=True,
		is_lost=False,
		powder_batch__status__in=[PowderBatch.READY_FOR_PLATE, PowderBatch.CLOSED],
	).count()

	return render(request, 'samples/landing.html', {
		'recent_days': recent_days,
		'powder_batches_recent': powder_batches_recent,
		'lysate_batches_recent': lysate_batches_recent,
		'extraction_batches_recent': extraction_batches_recent,
		'library_batches_recent': library_batches_recent,
		'capture_batches_recent': capture_batches_recent,
		'sequencing_runs_recent': sequencing_runs_recent,
		'modifier_labels': modifier_labels,
		'powders_ready_to_plate_count': powders_ready_to_plate_count,
	})

@login_required
@user_passes_test(is_active_wetlab, login_url='/samples/denied', redirect_field_name=None)
def sample_prep_queue(request):
	page_number = request.GET.get('page', 1)
	page_size = request.GET.get('page_size', 25)
	whole_queue = SamplePrepQueue.objects.filter(powder_batch=None).order_by('priority', 'id')
	paginator = Paginator(whole_queue, page_size)
	page_obj = paginator.get_page(page_number)
	page_obj.ordered = True
	
	if request.method == 'POST':
		formset = SamplePrepQueueFormset(request.POST, request.FILES, form_kwargs={'user': request.user})
		
		if formset.is_valid():
			formset.save()
	elif request.method == 'GET':
		formset = SamplePrepQueueFormset(queryset=page_obj, form_kwargs={'user': request.user})
	
	return render(request, 'samples/generic_formset.html', { 'title': 'Sample Prep Queue', 'page_obj': page_obj, 'formset': formset, 'submit_button_text': 'Update queue entries' } )

@login_required
@user_passes_test(is_active_wetlab, login_url='/samples/denied', redirect_field_name=None)
def sample_prep_queue_view(request):
	# show unassigned samples
	sample_queue = SamplePrepQueue.objects.filter(Q(powder_batch=None)).select_related('sample').select_related('sample_prep_protocol').order_by('priority', 'id')
	return render(request, 'samples/sample_prep_queue_view.html', { 'queued_samples': sample_queue } )
	
@login_required
@user_passes_test(is_active_wetlab, login_url='/samples/denied', redirect_field_name=None)
def sample_prep_queue_spreadsheet(request):
	sample_queue = SamplePrepQueue.objects.filter(Q(powder_batch=None)).select_related('sample').select_related('sample_prep_protocol').order_by('priority', 'id')
	
	response = HttpResponse(content_type='text/csv')
	response['Content-Disposition'] = f'attachment; filename="sample_prep_queue.txt"'

	writer = csv.writer(response, delimiter='\t')
	# header
	writer.writerow(SamplePrepQueue.spreadsheet_header())
	for x in sample_queue:
		writer.writerow(x.to_spreadsheet_row())
	return response
	
@login_required
@user_passes_test(is_active_wetlab, login_url='/samples/denied', redirect_field_name=None)
def powder_prep_queue_view(request):
	# show unassigned powders
	sample_queue = PowderPrepQueue.objects.filter(Q(powder_batch=None)).select_related('sample').select_related('sample_prep_protocol').order_by('priority', 'id')
	return render(request, 'samples/powder_prep_queue_view.html', { 'queued_samples': sample_queue } )
	
@login_required
@user_passes_test(is_active_wetlab, login_url='/samples/denied', redirect_field_name=None)
def powder_prep_queue_spreadsheet(request):
	sample_queue = PowderPrepQueue.objects.filter(Q(powder_batch=None)).select_related('sample').select_related('sample_prep_protocol').order_by('priority', 'id')
	
	response = HttpResponse(content_type='text/csv')
	response['Content-Disposition'] = f'attachment; filename="powder_prep_queue.txt"'

	writer = csv.writer(response, delimiter='\t')
	# header
	writer.writerow(PowderPrepQueue.spreadsheet_header())
	for x in sample_queue:
		writer.writerow(x.to_spreadsheet_row())
	return response

@login_required
@user_passes_test(is_active_wetlab, login_url='/samples/denied', redirect_field_name=None)
def control_types(request):
	if request.method == 'POST':
		formset = ControlTypeFormset(request.POST, form_kwargs={'user': request.user})
		
		if formset.is_valid():
			formset.save()
		
	elif request.method == 'GET':
		page_number = request.GET.get('page', 1)
		page_size = request.GET.get('page_size', 25)
		whole_queue = ControlType.objects.all()
		paginator = Paginator(whole_queue, page_size)
		page_obj = paginator.get_page(page_number)
		page_obj.ordered = True
		formset = ControlTypeFormset(queryset=page_obj, form_kwargs={'user': request.user})
	return render(request, 'samples/generic_formset.html', { 'title': 'Control Types', 'page_obj': page_obj, 'formset': formset, 'submit_button_text': 'Update control types' } )

# show all powder batches
@login_required
@user_passes_test(is_active_wetlab, login_url='/samples/denied', redirect_field_name=None)
def powder_batches(request):
	wetlab_staff = WetLabStaff.objects.get(login_user=request.user)
	form = PowderBatchForm(user=request.user, initial={'technician': wetlab_staff.initials()})
	perform_plated_count = 'plated_count' in request.GET
	
	if request.method == 'POST':
		form = PowderBatchForm(request.POST, user=request.user)
		if form.is_valid():
			powder_batch = form.save(commit=False)
			if not PowderBatch.objects.filter(pk=powder_batch.pk).exists():
				powder_batch.technician_fk = wetlab_staff
			powder_batch.save()
			return redirect(f'{reverse("powder_batch_assign_samples")}?name={powder_batch.name}')

	if 'all' in request.GET:
		batches = PowderBatch.objects.all()
	else:
		batches = PowderBatch.objects.filter(status__lt=PowderBatch.CLOSED)
	if 'fast' not in request.GET:
		batches = batches.annotate(
					Count('sampleprepqueue', distinct=True),
					Count('powdersample', distinct=True),
					num_queue_entries = Count('sampleprepqueue', distinct=True) + Count('powderprepqueue', distinct=True),
					num_lysate_batch_layouts = Count('lysatebatchlayout', distinct=True),
					low_complexity_count=Count('sampleprepqueue', distinct=True, filter=Q(sampleprepqueue__sample__expected_complexity__description__iexact='low')) + Count('powderprepqueue', distinct=True, filter=Q(powderprepqueue__sample__expected_complexity__description__iexact='low')),
					high_complexity_count=Count('sampleprepqueue', distinct=True, filter=Q(sampleprepqueue__sample__expected_complexity__description__iexact='high')) + Count('powderprepqueue', distinct=True, filter=Q(powderprepqueue__sample__expected_complexity__description__iexact='high')),
					priority_count = Count('sampleprepqueue', distinct=True, filter=Q(sampleprepqueue__priority=0)) + Count('powderprepqueue', distinct=True, filter=Q(powderprepqueue__priority=0)),
					)
	batches = batches.order_by('status', '-id')
	return render(request, 'samples/powder_batches.html', {'powder_batches' : batches, 'form' : form, 'plated_count': perform_plated_count, } )

@login_required
@user_passes_test(is_active_wetlab, login_url='/samples/denied', redirect_field_name=None)
def powder_batch_assign_samples(request):
	powder_batch_name = request.GET['name']
	powder_batch = PowderBatch.objects.get(name=powder_batch_name)
	if request.method == 'POST':
		form = PowderBatchForm(request.POST, user=request.user, instance=powder_batch)
		
		if form.is_valid():
			form.save()
			
			# these are the ticked checkboxes. Values are the ids of SamplePrepQueue objects
			sample_prep_ids = request.POST.getlist('sample_checkboxes[]')
			# accounting for sample prep queue and samples, including assigning Reich Lab sample ID
			# powder queue checkboxes are separate
			powder_prep_ids = request.POST.getlist('powder_checkboxes[]')
			
			# allow only all sample or all powder batches, not mixed batches
			if not (len(sample_prep_ids) > 0 and len(powder_prep_ids) > 0):
				powder_batch.assign_sample_prep_queue_entries(sample_prep_ids, request.user)
				powder_batch.assign_powder_prep_queue_entries(powder_prep_ids, request.user)
				
				if powder_batch.status not in [powder_batch.STOP, powder_batch.OPEN]:
					return redirect(f'{reverse("powder_samples")}?powder_batch={powder_batch_name}')
			else:
				# this should be detected and prevented in HTML
				raise ValueError('Powder batch contains both samples and powders')
			
		
	elif request.method == 'GET':
		form = PowderBatchForm(user=request.user, initial={'name': powder_batch_name, 'date': powder_batch.date, 'status': powder_batch.status, 'notes': powder_batch.notes}, instance=powder_batch)
	
	# show samples assigned to this powder batch and unassigned samples
	sample_queue = SamplePrepQueue.objects.filter(Q(powder_batch=None, powder_sample=None) | Q(powder_batch=powder_batch)).select_related('sample').select_related('sample_prep_protocol').order_by('priority', 'id')
	# count for feedback
	num_sample_prep = SamplePrepQueue.objects.filter(powder_batch=powder_batch).count()
	
	# samples starting from powder
	powder_queue = PowderPrepQueue.objects.filter(Q(powder_batch=None) | Q(powder_batch=powder_batch)).select_related('sample').select_related('sample_prep_protocol').order_by('priority', 'id')
	num_powder_prep = PowderPrepQueue.objects.filter(powder_batch=powder_batch).count()
	
	num_powder_samples = PowderSample.objects.filter(powder_batch=powder_batch).count()
	return render(request, 'samples/powder_batch_assign_sample.html', { 'queued_samples': sample_queue, 'queued_powders': powder_queue, 'powder_batch_name': powder_batch_name, 'form': form, 'num_sample_prep': num_sample_prep, 'num_powder_samples': num_powder_samples, 'num_powder_prep': num_powder_prep } )
	
@login_required
@user_passes_test(is_active_wetlab, login_url='/samples/denied', redirect_field_name=None)
def powder_batch_delete(request):
	powder_batch_name = request.GET['batch_name']
	try:
		powder_batch = PowderBatch.objects.get(name=powder_batch_name)
		powder_batch_form = PowderBatchForm(instance=powder_batch, user=request.user)
		powder_batch_form.disable_fields()
	except PowderBatch.DoesNotExist:
		return HttpResponse(f'{powder_batch_name} no longer exists.')
	
	if request.method == 'POST':
		print(f'request to delete {powder_batch_name}')
		powder_batch.delete()
		return redirect(f'{reverse("powder_batches")}')
		
	return render(request, 'samples/delete_batch.html', {'form': powder_batch_form, 'batch_type': 'Powder Batch', 'batch_name': powder_batch_name, 'cancel_link': 'powder_batch'})

# Edit the powder samples in a powder batch
@login_required
@user_passes_test(is_active_wetlab, login_url='/samples/denied', redirect_field_name=None)
def powder_samples(request):
	powder_batch_name = request.GET['powder_batch']
	powder_batch = PowderBatch.objects.get(name=powder_batch_name)
	
	if request.method == 'POST':
		powder_batch_form = PowderBatchForm(request.POST, instance=powder_batch, user=request.user)
		powder_batch_entry_formset = PreparedPowderSampleFormset(request.POST, request.FILES, form_kwargs={'user': request.user})
		
		if powder_batch_form.is_valid():
			powder_batch_form.save()
		if powder_batch_entry_formset.is_valid():
			powder_batch_entry_formset.save()
		# do not require the formset to be valid to switch back to open
		if powder_batch_form.is_valid() and (powder_batch.status in [powder_batch.OPEN, powder_batch.STOP]):
				return redirect(f'{reverse("powder_batch_assign_samples")}?name={powder_batch_name}')
		
	elif request.method == 'GET':
		powder_batch_form = PowderBatchForm(initial={'name': powder_batch_name, 'date': powder_batch.date, 'status': powder_batch.status, 'notes': powder_batch.notes}, instance=powder_batch, user=request.user)

		powder_batch_entry_formset = PreparedPowderSampleFormset(queryset=LysateBatchLayout.objects.filter(Q(powder_batch=powder_batch) | Q(powder_sample__powder_batch=powder_batch) ).distinct().order_by('powder_sample__sample__reich_lab_id'), form_kwargs={'user': request.user})
	
	# open can have new samples assigned
	return render(request, 'samples/powder_samples.html', { 'powder_batch_name': powder_batch_name, 'powder_batch_form': powder_batch_form, 'formset': powder_batch_entry_formset} )
	
# return a spreadsheet version of data for offline editing
@login_required
@user_passes_test(is_active_wetlab, login_url='/samples/denied', redirect_field_name=None)
def powder_samples_spreadsheet(request):
	powder_batch_name = request.GET['powder_batch_name']
	powder_batch = PowderBatch.objects.get(name=powder_batch_name)
	
	cumulative = request.GET.__contains__('cumulative')
	cumulative_str = '_cumulative' if cumulative else ''
	response = HttpResponse(content_type='text/csv')
	response['Content-Disposition'] = f'attachment; filename="powder_batch_{powder_batch_name}{cumulative_str}.txt"'

	writer = csv.writer(response, delimiter='\t')
	# header
	writer.writerow(LysateBatchLayout.spreadsheet_header_powder(cumulative))
	powder_samples_by_lysate_layout = powder_batch.lysate_layout_elements()
	for powder_sample_by_lysate_layout in powder_samples_by_lysate_layout:
		writer.writerow(powder_sample_by_lysate_layout.to_spreadsheet_row_powder(cumulative))
	return response
	
@login_required
@user_passes_test(is_active_wetlab, login_url='/samples/denied', redirect_field_name=None)
def powder_samples_spreadsheet_upload(request):
	powder_batch_name = request.GET['powder_batch_name']
	if request.method == 'POST':
		powder_batch = PowderBatch.objects.get(name=powder_batch_name)
		spreadsheet_form = SpreadsheetForm(request.POST, request.FILES)
		print(f'powder sample spreadsheet {powder_batch_name}')
		if spreadsheet_form.is_valid():
			spreadsheet = request.FILES.get('spreadsheet')
			powder_batch.powder_samples_from_lysate_layout_spreadsheet(spreadsheet, request.user)
			message = 'Values updated'
	else:
		spreadsheet_form = SpreadsheetForm()
		message = ''
	return render(request, 'samples/spreadsheet_upload.html', { 'title': f'Powder batch samples for {powder_batch_name}', 'form': spreadsheet_form, 'message': message} )

@login_required
@user_passes_test(is_active_wetlab, login_url='/samples/denied', redirect_field_name=None)
def extraction_protocols(request):
	if request.method == 'POST':
		extraction_protocol_formset = ExtractionProtocolFormset(request.POST, request.FILES, form_kwargs={'user': request.user})
		if extraction_protocol_formset.is_valid():
			print('valid extraction protocol formset')
			extraction_protocol_formset.save()
		
	elif request.method == 'GET':
		extraction_protocol_formset = ExtractionProtocolFormset(queryset=ExtractionProtocol.objects.all().order_by('-end_date'), form_kwargs={'user': request.user})
	
	# open can have new samples assigned
	return render(request, 'samples/extraction_protocols.html', { 'formset': extraction_protocol_formset } )
	
@login_required
@user_passes_test(is_active_wetlab, login_url='/samples/denied', redirect_field_name=None)
def control_sets(request):
	control_sets_all = ControlSet.objects.all().order_by('layout_name')
	
	if request.method == 'POST':
		form  = ControlSetForm(request.POST, user=request.user)
		if form.is_valid():
			form.save()
		
	elif request.method == 'GET':
		form = ControlSetForm(user=request.user)
	# open can have new samples assigned
	return render(request, 'samples/control_sets.html', { 'form': form, 'control_sets': control_sets_all } )
	
@login_required
@user_passes_test(is_active_wetlab, login_url='/samples/denied', redirect_field_name=None)
def control_set(request):
	control_set_name = request.GET['control_set_name']
	control_set_instance = ControlSet.objects.get(layout_name=control_set_name)
	
	if request.method == 'POST':
		form  = ControlSetForm(request.POST, instance=control_set_instance, user=request.user)
		formset = ControlLayoutFormset(request.POST, request.FILES, form_kwargs={'user': request.user})
		if form.is_valid():
			form.save()
		if formset.is_valid():
			formset.save()
		
	elif request.method == 'GET':
		
		form = ControlSetForm(instance=control_set_instance, user=request.user)
		formset = ControlLayoutFormset(queryset=ControlLayout.objects.filter(control_set=control_set_instance), form_kwargs={'user': request.user})
	
	return render(request, 'samples/control_set.html', { 'form': form, 'formset': formset, 'layout_name': control_set_name } )

@login_required
@user_passes_test(is_active_wetlab, login_url='/samples/denied', redirect_field_name=None)
def lysate_batch (request):
	if request.method == 'POST':
		lysate_batch_form = LysateBatchForm(request.POST, user=request.user)
		if lysate_batch_form.is_valid():
			lysate_batch_instance = lysate_batch_form.save(commit=False)
			if not LysateBatch.objects.filter(pk=lysate_batch_instance.pk).exists():
				if lysate_batch_instance.technician_fk == None:
					wetlab_staff = WetLabStaff.objects.get(login_user=request.user)
					lysate_batch_instance.technician_fk = wetlab_staff
					lysate_batch_instance.technician = wetlab_staff.initials()
			lysate_batch_instance.save()
		
	elif request.method == 'GET':
		lysate_batch_form = LysateBatchForm(user=request.user)
	
	lysate_batches = LysateBatch.objects.all().order_by('-id')
	# open can have new samples assigned
	return render(request, 'samples/lysate_batch.html', { 'lysate_batch_form': lysate_batch_form, 'lysate_batches': lysate_batches } )

@login_required
@user_passes_test(is_active_wetlab, login_url='/samples/denied', redirect_field_name=None)
def lysate_batch_assign_powder(request):
	lysate_batch_name = request.GET['lysate_batch_name']
	lysate_batch = LysateBatch.objects.get(batch_name=lysate_batch_name)
	if request.method == 'POST':
		lysate_batch_form = LysateBatchForm(request.POST, instance=lysate_batch, user=request.user)
		if lysate_batch_form.is_valid():
			print('valid lysate_batch form')
			lysate_batch_form.save()
			
			ticked_checkboxes = request.POST.getlist('powder_sample_checkboxes[]')
			layout_ids, powder_sample_ids =layout_and_content_lists(ticked_checkboxes)
			# layout deletes and recreates controls, which would orphan existing lysates
			if 'assign_and_layout' in request.POST and lysate_batch.has_lysates():
				return HttpResponse(f'{lysate_batch_name} already has lysates, so layout cannot be redone.')
			# validate number of selections
			total_wells = lysate_batch.num_controls() + len(layout_ids) + len(powder_sample_ids)
			# now that all powder samples are assigned from preweighted LysateBatchLayout elements, there should be no powder_sample_ids without layout_ids
			if len(powder_sample_ids) > 0:
				raise ValueError('Unexpected powder_sample_ids without layout_ids ' + ' '.join(powder_sample_ids))
			if total_wells > PLATE_WELL_COUNT:
				return HttpResponse(f'Too many powders and controls {total_wells}')
			
			lysate_batch.restrict_layout_elements(layout_ids, request.user)
			lysate_batch.assign_powder_samples(layout_ids, request.user)
			LYSATES_CREATED = [lysate_batch.IN_PROGRESS, lysate_batch.CLOSED]
			if 'assign_and_layout' in request.POST:
				print(f'lysate batch layout {lysate_batch_name}')
				lysate_batch.assign_layout(request.user)
				if lysate_batch.status in LYSATES_CREATED:
					lysate_batch.create_lysates(request.user)
				return redirect(f'{reverse("lysate_batch_plate_layout")}?lysate_batch_name={lysate_batch_name}')
			elif 'assign_and_fill_empty_with_library_controls' in request.POST:
				print(f'lysate batch layout {lysate_batch_name}')
				lysate_batch.fill_empty_wells_with_library_negatives(request.user)
				if lysate_batch.status in LYSATES_CREATED:
					lysate_batch.create_lysates(request.user)
				return redirect(f'{reverse("lysate_batch_plate_layout")}?lysate_batch_name={lysate_batch_name}')
			elif lysate_batch.status in LYSATES_CREATED:
				lysate_batch.create_lysates(request.user)
				return redirect(f'{reverse("lysates_in_batch")}?lysate_batch_name={lysate_batch_name}')
			lysate_batch_form = LysateBatchForm(instance=lysate_batch, user=request.user)
		
	elif request.method == 'GET':
		lysate_batch_form = LysateBatchForm(instance=lysate_batch, user=request.user)
		
	existing_controls = LysateBatchLayout.objects.filter(lysate_batch=lysate_batch, control_type__isnull=False)
	
	layout_powder_samples_already_selected = LysateBatchLayout.objects.filter(lysate_batch=lysate_batch, control_type=None).order_by('row', 'column', 'powder_batch', 'powder_sample__sample__reich_lab_id').select_related('powder_sample')
	powder_samples_unselected = LysateBatchLayout.objects.filter(lysate_batch=None, is_lost=False, powder_batch__status__in=[PowderBatch.READY_FOR_PLATE, PowderBatch.CLOSED]).order_by('powder_batch', 'powder_sample__sample__reich_lab_id')
	
	powder_samples = {}
	for layout_element in layout_powder_samples_already_selected:
		powder_samples[layout_element.powder_sample] = True
	assigned_powder_samples_count = len(powder_samples)
	# count wells
	occupied_well_count, num_non_control_assignments = occupied_wells(LysateBatchLayout.objects.filter(lysate_batch=lysate_batch))
	
	return render(request, 'samples/lysate_batch_assign_powder.html', { 'lysate_batch_name': lysate_batch_name, 'assigned_powder_samples': layout_powder_samples_already_selected, 'powder_samples': powder_samples_unselected, 'assigned_powder_samples_count': assigned_powder_samples_count, 'control_count': len(existing_controls), 'num_assignments': num_non_control_assignments, 'occupied_wells': occupied_well_count, 'form': lysate_batch_form  } )
	
@login_required
@user_passes_test(is_active_wetlab, login_url='/samples/denied', redirect_field_name=None)
def lysate_batch_delete(request):
	lysate_batch_name = request.GET['batch_name']
	try:
		lysate_batch = LysateBatch.objects.get(batch_name=lysate_batch_name)
		lysate_batch_form = LysateBatchForm(instance=lysate_batch, user=request.user)
		lysate_batch_form.disable_fields()
	except LysateBatch.DoesNotExist:
		return HttpResponse(f'{lysate_batch_name} no longer exists.')
	
	if request.method == 'POST':
		print(f'request to delete {lysate_batch_name}')
		lysate_batch.restrict_layout_elements([], request.user)
		lysate_batch.delete()
		return redirect(f'{reverse("lysate_batch")}')
		
	return render(request, 'samples/delete_batch.html', {'form': lysate_batch_form, 'batch_type': 'Lysate Batch', 'batch_name': lysate_batch_name, 'cancel_link': 'lysate_batch'})
	
@login_required
@user_passes_test(is_active_wetlab, login_url='/samples/denied', redirect_field_name=None)
def lysates_in_batch(request):
	lysate_batch_name = request.GET['lysate_batch_name']
	lysate_batch = LysateBatch.objects.get(batch_name=lysate_batch_name)
	
	if request.method == 'POST':
		lysate_batch_form = LysateBatchForm(request.POST, instance=lysate_batch, user=request.user)
		lysates_formset = LysateFormset(request.POST, request.FILES, form_kwargs={'user': request.user})
		
		if lysate_batch_form.is_valid():
			lysate_batch_form.save()
		if lysates_formset.is_valid():
			lysates_formset.save()
		if lysate_batch_form.is_valid() and lysates_formset.is_valid():
			if lysate_batch.status == lysate_batch.OPEN:
				return redirect(f'{reverse("lysate_batch_assign_powder")}?lysate_batch_name={lysate_batch_name}')
		
	elif request.method == 'GET':
		#powder_batch_form = PowderBatchForm(initial={'name': powder_batch_name, 'date': powder_batch.date, 'status': powder_batch.status, 'notes': powder_batch.notes}, instance=powder_batch, user=request.user)
		lysate_batch_form = LysateBatchForm(instance=lysate_batch, user=request.user)
		lysates_formset = LysateFormset(queryset=Lysate.objects.filter(lysate_batch=lysate_batch).order_by('lysatebatchlayout__column', 'lysatebatchlayout__row', 'sample__reich_lab_id'), form_kwargs={'user': request.user})
	
	return render(request, 'samples/lysates_in_batch.html', { 'lysate_batch_name': lysate_batch_name, 'lysate_batch': lysate_batch, 'lysate_batch_form': lysate_batch_form, 'formset': lysates_formset} )
	
# return a spreadsheet version of data for offline editing
@login_required
@user_passes_test(is_active_wetlab, login_url='/samples/denied', redirect_field_name=None)
def lysates_spreadsheet(request):
	lysate_batch_name = request.GET['lysate_batch_name']
	lysate_batch = LysateBatch.objects.get(batch_name=lysate_batch_name)
	
	cumulative = request.GET.__contains__('cumulative')
	cumulative_str = '_cumulative' if cumulative else ''
	response = HttpResponse(content_type='text/csv')
	response['Content-Disposition'] = f'attachment; filename="{lysate_batch_name}_lysate_batch{cumulative_str}.txt"'

	writer = csv.writer(response, delimiter='\t')
	# header
	writer.writerow(LysateBatchLayout.spreadsheet_header(cumulative))
	lysates = LysateBatchLayout.objects.filter(lysate_batch=lysate_batch).order_by('column', 'row', 'lysate__sample__reich_lab_id')
	for lysate in lysates:
		writer.writerow(lysate.to_spreadsheet_row(cumulative))
	return response
	
@login_required
@user_passes_test(is_active_wetlab, login_url='/samples/denied', redirect_field_name=None)
def lysates_spreadsheet_upload(request):
	lysate_batch_name = request.GET['lysate_batch_name']
	if request.method == 'POST':
		spreadsheet_form = SpreadsheetForm(request.POST, request.FILES)
		print(f'lysates spreadsheet {lysate_batch_name}')
		if spreadsheet_form.is_valid():
			spreadsheet = request.FILES.get('spreadsheet')
			lysate_batch = LysateBatch.objects.get(batch_name=lysate_batch_name)
			lysate_batch.lysates_from_spreadsheet(spreadsheet, request.user)
			message = 'Values updated'
	else:
		spreadsheet_form = SpreadsheetForm()
		message = ''
	return render(request, 'samples/spreadsheet_upload.html', { 'title': f'Lysates for {lysate_batch_name}', 'form': spreadsheet_form, 'message': message} )

def reich_lab_sample_number_from_string(s):
	if s.startswith('S'):
		return int(s[1:])
	else:
		return int(s)

@login_required
def sample(request):
	form = SampleImageForm()
	photo_access = is_active_wetlab(request.user)
	
	if request.method == 'POST':
		form = SampleImageForm(request.POST, request.FILES)
		if form.is_valid() and photo_access:
			reich_lab_sample_number = reich_lab_sample_number_from_string(request.GET['sample'])
			sample_control_letter = request.GET.get('sample_control', '')
			print(reich_lab_sample_number)
			photo = request.FILES.get('photo')
			label = form.cleaned_data['image_type']
			save_sample_photo(photo, reich_lab_sample_number, label)
		else:
			print('invalid sample photo form')
		
	elif request.method == 'GET':
		# database, not Reich Lab ID
		reich_lab_sample_number = reich_lab_sample_number_from_string(request.GET['sample'])
		sample_control_letter = request.GET.get('sample_control', '')
	
	sample = Sample.objects.get(reich_lab_id=reich_lab_sample_number, control=sample_control_letter)
	collaborator_id = sample.skeletal_code
	
	images = photo_list(reich_lab_sample_number)
	return render(request, 'samples/sample.html', { 'reich_lab_sample_number': reich_lab_sample_number, 'collaborator_id': collaborator_id, 'images': images, 'form': form, 'photo_access': photo_access} )
	
@login_required
@user_passes_test(is_active_wetlab, login_url='/samples/denied', redirect_field_name=None)
def delete_sample_photo(request):
	photo_filename = request.GET['photo_filename']
	reich_lab_sample_number = int(request.GET['reich_lab_sample_number'])
	
	sample_redirect_url = reverse("sample")
	query_string = urlencode({'sample': reich_lab_sample_number})
	url = f'{sample_redirect_url}?{query_string}'
	
	if request.method == 'POST':
		print(f'request to delete {photo_filename}')
		delete_photo(photo_filename, reich_lab_sample_number)
		return redirect(url)
		
	return render(request, 'samples/confirm_delete_sample_photo.html', {'image': photo_filename, 'link': url } )
	
class SampleListView(LoginRequiredMixin, FormMixin, ListView):
	model = Sample
	paginate_by = 10
	form_class = SampleSummaryLookupForm
	
	def get_form_kwargs(self):
		kwargs = super().get_form_kwargs()
		# ensure form sees GET data so is_valid() can be True
		if self.request.method == "GET":
			kwargs.update({"data": self.request.GET})
		return kwargs
		
	def get_queryset(self):
		samples = Sample.objects.all()
		form = self.get_form()
		if form.is_valid():
			sample_number = form.cleaned_data['sample_number']
			sample_control = form.cleaned_data['sample_control']
			external_sample = form.cleaned_data['external_id']
			lysate = form.cleaned_data['lysate']
			library = form.cleaned_data['library']
			collaborator_id = form.cleaned_data['collaborator_id']
			period =  form.cleaned_data['period']
			culture =  form.cleaned_data['culture']
			site =  form.cleaned_data['site']
			
			if sample_number:
				samples = samples.filter(reich_lab_id=sample_number)
			if sample_control: 
				samples = samples.filter(control=sample_control)
			if external_sample:
				samples = samples.filter(id=external_sample.id)
			if lysate:
				samples = samples.filter(id=lysate.powder_sample.sample.id)
			if library:
				samples = samples.filter(id=library.get_sample().id)
			if collaborator_id:
				samples = samples.filter(Q(collaborator_code__contains=collaborator_id) | Q(skeletal_code__contains=collaborator_id) )
			if period:
				samples = samples.filter(periods=period)
			if culture:
				samples = samples.filter(cultures=culture)
			if site:
				samples = samples.filter(archaeological_assemblage__site=site)
		
		return samples
		
class SampleSummaryView(LoginRequiredMixin, DetailView):
	model = Sample
	template_name = 'samples/sample_summary.html'
	context_object_name = 'sample'
	
	def get_context_data(self, **kwargs):
		context = super().get_context_data(**kwargs)
		sample = self.object
		
		# apparently it's not possible to filter a queryset using a method
		context['powder_samples'] = PowderSample.objects.filter(sample=sample).order_by('powder_sample_id')
		context['lysate_layouts'] = LysateBatchLayout.objects.filter(Q(powder_sample__sample=sample) | Q(lysate__sample=sample) | Q(lysate__powder_sample__sample=sample)).distinct().select_related('lysate').order_by('lysate__reich_lab_lysate_number')
		
		extract_layouts = ExtractionBatchLayout.objects.filter(Q(extract__sample=sample) | Q(extract__lysate__powder_sample__sample=sample) | Q(extract__lysate__sample=sample) | Q(lysate__sample=sample)).distinct().select_related('extract').order_by('lysate__sample__reich_lab_id', 'lysate__reich_lab_lysate_number', 'extract__reich_lab_extract_number')
		external_extracts = Extract.objects.filter(sample=sample, extractionbatchlayout=None)
		external_extracts_fake_layout = [types.SimpleNamespace(extract=x) for x in external_extracts]
		extract_layouts = list(extract_layouts) + external_extracts_fake_layout
		extracts = [layout.extract for layout in extract_layouts]
		context['extract_layouts'] = extract_layouts
		
		library_layouts = LibraryBatchLayout.objects.filter(Q(library__sample=sample) | Q(library__extract__in=extracts) | Q(extract__sample=sample) ).distinct().select_related('library').order_by('library__extract__lysate__sample__reich_lab_id',  'library__extract__lysate__reich_lab_lysate_number', 'library__extract__reich_lab_extract_number', 'library__reich_lab_library_number')
		libraries = [layout.library for layout in library_layouts.all()]
		captured_libraries = CaptureLayout.objects.filter(library__in=libraries).order_by('library__sample__reich_lab_id', 'library__extract__lysate__reich_lab_lysate_number',  'library__extract__reich_lab_extract_number', 'library__reich_lab_library_number', 'capture_batch__date')
		
		context['reich_lab_sample_number'] = sample.reich_lab_id
		context['external_id'] = sample.external_id
		context['date_entries'] = sample.dates()
		context['library_layouts'] = library_layouts
		context['captured_libraries'] = captured_libraries
		return context

PLATE_ROWS = 'ABCDEFGH'
WELL_PLATE_COLUMNS = range(1,13)

@login_required
@user_passes_test(is_active_wetlab, login_url='/samples/denied', redirect_field_name=None)
def lysate_batch_plate_layout(request):
	try:
		lysate_batch_name = request.GET['lysate_batch_name']
	except:
		lysate_batch_name = request.POST['lysate_batch_name']
	lysate_batch = LysateBatch.objects.get(batch_name=lysate_batch_name)
	
	if request.method == 'POST' and request.is_ajax():
		# JSON for a well plate layout
		#print(request.body)
		layout = request.POST['layout']
		objects_map = json.loads(layout)
		#print(objects_map)
		# Cannot have more than one powder per well
		duplicate_error_message = duplicate_positions_check(objects_map)
		if duplicate_error_message is not None:
			return HttpResponseBadRequest(duplicate_error_message)
		# propagate changes to database
		update_db_layout(request.user, objects_map, LysateBatchLayout.objects.filter(lysate_batch=lysate_batch), 'powder_sample', 'powder_sample_id')
		#print('ajax submission')
	elif request.method == 'POST':
		print('POST {lysate_batch_name}')
		raise ValueError('unexpected')
		
	layout_elements = LysateBatchLayout.objects.filter(lysate_batch=lysate_batch).select_related('powder_sample').select_related('control_type')
		
	objects_map = layout_objects_map_for_rendering(layout_elements, 'powder_sample', 'powder_sample_id')
		
	return render(request, 'samples/generic_layout.html', { 'layout_title': 'Powder Sample Layout For Lysate Batch', 'layout_name': lysate_batch_name, 'rows':PLATE_ROWS, 'columns':WELL_PLATE_COLUMNS, 'objects_map': objects_map, 'allow_layout_modifications': (lysate_batch.status == lysate_batch.OPEN) } )

@login_required
@user_passes_test(is_active_wetlab, login_url='/samples/denied', redirect_field_name=None)
def lost_powder(request):
	page_number = request.GET.get('page', 1)
	page_size = request.GET.get('page_size', 25)
	whole_queue = LysateBatchLayout.objects.filter(lysate_batch=None, is_lost=True).order_by('-modification_timestamp')
	paginator = Paginator(whole_queue, page_size)
	page_obj = paginator.get_page(page_number)
	page_obj.ordered = True
		
	if request.method == 'POST':
		formset = LostPowderFormset(request.POST, form_kwargs={'user': request.user})
		
		if formset.is_valid():
			formset.save()
		
	elif request.method == 'GET':
		formset = LostPowderFormset(queryset=page_obj, form_kwargs={'user': request.user})
	return render(request, 'samples/generic_formset.html', { 'title': 'Lost Powder', 'page_obj': page_obj, 'formset': formset, 'submit_button_text': 'Update lost powder' } )
	
@login_required
@user_passes_test(is_active_wetlab, login_url='/samples/denied', redirect_field_name=None)
def lysate_batch_to_extract_batch(request):
	lysate_batch_name = request.GET['lysate_batch_name']
	lysate_batch = LysateBatch.objects.get(batch_name=lysate_batch_name)
	if request.method == 'POST':
		form = LysateBatchToExtractBatchForm(request.POST)
		if form.is_valid():
			extract_batch_name = form.cleaned_data['extract_batch_name']
			rotated = form.cleaned_data['rotated']
			extract_batch = lysate_batch.create_extract_batch(extract_batch_name, request.user)
			if rotated:
				extract_batch.rotate(request.user)
			return redirect(f'{reverse("extract_batch_assign_lysate")}?extract_batch_name={extract_batch_name}')
			
	elif request.method == 'GET':
		form = LysateBatchToExtractBatchForm()
		# Set name for first extraction batch. Duplicates will prompt for new name and need to be set manually. 
		form.initial['extract_batch_name'] = f'{lysate_batch_name.rsplit("_")[0]}_RE'
		
	return render(request, 'samples/batch_transition.html', { 'form': form, 
						'source_batch_name': lysate_batch_name,
						'source_batch_type': 'Lysate Batch',
						'new_batch_type': 'Extract Batch'
						} )
	
@login_required
@user_passes_test(is_active_wetlab, login_url='/samples/denied', redirect_field_name=None)
def extract_batch(request):
	if request.method == 'POST':
		extract_batch_form = ExtractionBatchForm(request.POST, user=request.user)
		if extract_batch_form.is_valid():
			extract_batch_instance = extract_batch_form.save(commit=False)
			if not ExtractionBatch.objects.filter(pk=extract_batch_instance.pk).exists():
				if extract_batch_instance.technician_fk == None:
					wetlab_staff = WetLabStaff.objects.get(login_user=request.user)
					extract_batch_instance.technician_fk = wetlab_staff
					extract_batch_instance.technician = wetlab_staff.initials()
			extract_batch_instance.save()
		
	elif request.method == 'GET':
		extract_batch_form = ExtractionBatchForm(user=request.user)
	
	extract_batches = ExtractionBatch.objects.all().order_by('-id')
	# open can have new samples assigned
	return render(request, 'samples/extract_batch.html', { 'extract_batch_form': extract_batch_form, 'extract_batches': extract_batches } )
	
@login_required
@user_passes_test(is_active_wetlab, login_url='/samples/denied', redirect_field_name=None)
def extract_batch_assign_lysate(request):
	extract_batch_name = request.GET['extract_batch_name']
	extract_batch = ExtractionBatch.objects.get(batch_name=extract_batch_name)
	if request.method == 'POST':
		extract_batch_form = ExtractionBatchForm(request.POST, instance=extract_batch, user=request.user)
		if extract_batch_form.is_valid():
			print('valid extract_batch form')
			extract_batch_form.save()
			
			# iterate through the checkboxes and change states
			ticked_checkboxes = request.POST.getlist('lysate_checkboxes[]')
			layout_ids, lysate_ids =layout_and_content_lists(ticked_checkboxes)
			# tickbox name is lysate object id (int)
			extract_batch.restrict_layout_elements(layout_ids)
			# extra lysates are not currently listed, so there are none to add
			
			EXTRACTED = [extract_batch.IN_PROGRESS, extract_batch.CLOSED]
			if extract_batch.status in EXTRACTED:
				extract_batch.create_extracts(request.user)
				return redirect(f'{reverse("extracts_in_batch")}?extract_batch_name={extract_batch_name}')
		
	elif request.method == 'GET':
		extract_batch_form = ExtractionBatchForm(instance=extract_batch, user=request.user)
		
	existing_controls = ExtractionBatchLayout.objects.filter(extract_batch=extract_batch, control_type__isnull=False)
	
	already_selected_lysate_layout_elements = ExtractionBatchLayout.objects.filter(extract_batch=extract_batch, control_type=None).order_by('column', 'row')
	
	# count distinct lysates
	lysates = {}
	for layout_element in already_selected_lysate_layout_elements:
		lysates[layout_element.lysate] = True
	assigned_lysates_count = len(lysates)
	# count wells
	occupied_well_count, num_non_control_assignments = occupied_wells(ExtractionBatchLayout.objects.filter(extract_batch=extract_batch))
	
	return render(request, 'samples/extract_batch_assign_lysate.html', { 'extract_batch_name': extract_batch_name, 'assigned_lysates': already_selected_lysate_layout_elements, 'assigned_lysates_count': assigned_lysates_count, 'control_count': len(existing_controls), 'num_assignments': num_non_control_assignments, 'occupied_wells': occupied_well_count, 'form': extract_batch_form  } )
	
@login_required
@user_passes_test(is_active_wetlab, login_url='/samples/denied', redirect_field_name=None)
def extract_batch_delete(request):
	extract_batch_name = request.GET['batch_name']
	try:
		extract_batch = ExtractionBatch.objects.get(batch_name=extract_batch_name)
		extract_batch_form = ExtractionBatchForm(instance=extract_batch, user=request.user)
		extract_batch_form.disable_fields()
	except ExtractionBatch.DoesNotExist:
		return HttpResponse(f'{extract_batch_name} no longer exists.')
	
	if request.method == 'POST':
		print(f'request to delete {extract_batch_name}')
		extract_batch.delete()
		return redirect(f'{reverse("extract_batch")}')
		
	return render(request, 'samples/delete_batch.html', {'form': extract_batch_form, 'batch_type': 'Extract Batch', 'batch_name': extract_batch_name, 'cancel_link': 'extract_batch'})
	
# allow adding any lysate to this batch, free form
@login_required
@user_passes_test(is_active_wetlab, login_url='/samples/denied', redirect_field_name=None)
def extract_batch_add_lysate(request):
	pass

@login_required
@user_passes_test(is_active_wetlab, login_url='/samples/denied', redirect_field_name=None)
def extract_batch_layout(request):
	try:
		extract_batch_name = request.GET['extract_batch_name']
	except:
		extract_batch_name = request.POST['extract_batch_name']
	extract_batch = ExtractionBatch.objects.get(batch_name=extract_batch_name)
	layout_element_queryset = ExtractionBatchLayout.objects.filter(extract_batch=extract_batch)
		
	if request.method == 'POST' and request.is_ajax():
		# JSON for a well plate layout
		#print(request.body)
		layout = request.POST['layout']
		objects_map = json.loads(layout)
		#print(objects_map)
		# Cannot have more than one powder per well
		duplicate_error_message = duplicate_positions_check(objects_map)
		if duplicate_error_message is not None:
			return HttpResponseBadRequest(duplicate_error_message)
		# propagate changes to database
		update_db_layout(request.user, objects_map, ExtractionBatchLayout.objects.filter(extract_batch=extract_batch), 'lysate', 'lysate_id')
	elif request.method == 'POST':
		print('POST {extract_batch_name}')
		raise ValueError('unexpected')
		
	layout_elements = ExtractionBatchLayout.objects.filter(extract_batch=extract_batch).select_related('lysate').select_related('control_type')
		
	objects_map = layout_objects_map_for_rendering(layout_elements, 'lysate', 'lysate_id')
		
	return render(request, 'samples/generic_layout.html', { 'layout_title': 'Lysate Layout For Extract Batch', 'layout_name': extract_batch_name, 'rows':PLATE_ROWS, 'columns':WELL_PLATE_COLUMNS, 'objects_map': objects_map, 'allow_layout_modifications': (extract_batch.status == extract_batch.OPEN)  } )
	
@login_required
@user_passes_test(is_active_wetlab, login_url='/samples/denied', redirect_field_name=None)
def extracts_in_batch(request):
	extract_batch_name = request.GET['extract_batch_name']
	extract_batch = ExtractionBatch.objects.get(batch_name=extract_batch_name)
	
	if request.method == 'POST':
		extract_batch_form = ExtractionBatchForm(request.POST, instance=extract_batch, user=request.user)
		extracts_formset = ExtractFormset(request.POST, request.FILES, form_kwargs={'user': request.user})
		
		if extract_batch_form.is_valid():
			extract_batch_form.save()
		if extracts_formset.is_valid():
			extracts_formset.save()
		if extract_batch_form.is_valid() and extracts_formset.is_valid():
			if extract_batch.status == extract_batch.OPEN:
				return redirect(f'{reverse("extract_batch_assign_lysate")}?extract_batch_name={extract_batch_name}')
		
	elif request.method == 'GET':
		extract_batch_form = ExtractionBatchForm(instance=extract_batch, user=request.user)
		extracts_formset = ExtractFormset(queryset=Extract.objects.filter(extract_batch=extract_batch).order_by('extractionbatchlayout__column', 'extractionbatchlayout__row', 'sample__reich_lab_id'), form_kwargs={'user': request.user})
	
	return render(request, 'samples/extracts_in_batch.html', { 'extract_batch_name': extract_batch_name, 'extract_batch': extract_batch, 'extract_batch_form': extract_batch_form, 'formset': extracts_formset} )
	
# return a spreadsheet version of data for offline editing
@login_required
@user_passes_test(is_active_wetlab, login_url='/samples/denied', redirect_field_name=None)
def extracts_spreadsheet(request):
	extract_batch_name = request.GET['extract_batch_name']
	extract_batch = ExtractionBatch.objects.get(batch_name=extract_batch_name)
	
	cumulative = request.GET.__contains__('cumulative')
	cumulative_str = '_cumulative' if cumulative else ''
	response = HttpResponse(content_type='text/csv')
	response['Content-Disposition'] = f'attachment; filename="{extract_batch_name}_extract_batch{cumulative_str}.txt"'

	writer = csv.writer(response, delimiter='\t')
	# header
	writer.writerow(ExtractionBatchLayout.spreadsheet_header(cumulative))
	extracts = ExtractionBatchLayout.objects.filter(extract_batch=extract_batch).order_by('column', 'row', 'extract__sample__reich_lab_id')
	for extract in extracts:
		writer.writerow(extract.to_spreadsheet_row(cumulative))
	return response

@login_required
@user_passes_test(is_active_wetlab, login_url='/samples/denied', redirect_field_name=None)
def extracts_spreadsheet_upload(request):
	extract_batch_name = request.GET['extract_batch_name']
	if request.method == 'POST':
		spreadsheet_form = SpreadsheetForm(request.POST, request.FILES)
		print(f'extracts spreadsheet {extract_batch_name}')
		if spreadsheet_form.is_valid():
			spreadsheet = request.FILES.get('spreadsheet')
			extract_batch = ExtractionBatch.objects.get(batch_name=extract_batch_name)
			extract_batch.extracts_from_spreadsheet(spreadsheet, request.user)
			message = UPDATED
	else:
		spreadsheet_form = SpreadsheetForm()
		message = ''
	return render(request, 'samples/spreadsheet_upload.html', { 'title': f'Extracts for {extract_batch_name}', 'form': spreadsheet_form, 'message': message} )
	
# A Crowd batch starts from the extract batch stage. 
@login_required
@user_passes_test(is_active_wetlab, login_url='/samples/denied', redirect_field_name=None)
def extract_batch_load_crowd(request):
	extract_batch_name = request.GET['extract_batch_name']
	if request.method == 'POST':
		spreadsheet_form = BatchUploadRotateableForm(request.POST, request.FILES)
		print(f'extracts crowd spreadsheet {extract_batch_name}')
		if spreadsheet_form.is_valid():
			spreadsheet = request.FILES.get('spreadsheet')
			extract_batch = ExtractionBatch.objects.get(batch_name=extract_batch_name)
			message = extract_batch.crowd_spreadsheet(spreadsheet, request.user)
			
			rotated = spreadsheet_form.cleaned_data['rotated']
			if rotated:
				extract_batch.rotate(request.user)
			message = f'Values updated. {message}'
	else:
		spreadsheet_form = BatchUploadRotateableForm()
		message = '''For each desired lysate, use either the lysate id or an existing derived library id.
			Column headers should be Lysate and Position or Library and Position.'''
	return render(request, 'samples/batch_load_file.html', { 'title': f'Extracts for {extract_batch_name}', 'form': spreadsheet_form, 'message': message, 'batch_type': 'extract batch', 'batch_name': extract_batch_name} )
	
@login_required
@user_passes_test(is_active_wetlab, login_url='/samples/denied', redirect_field_name=None)
def extract_batch_to_library_batch(request):
	extract_batch_name = request.GET['extract_batch_name']
	extract_batch = ExtractionBatch.objects.get(batch_name=extract_batch_name)
	if request.method == 'POST':
		form = ExtractBatchToLibraryBatchForm(request.POST)
		if form.is_valid():
			library_batch_name = form.cleaned_data['library_batch_name']
			extract_batch.create_library_batch(library_batch_name, request.user)
			return redirect(f'{reverse("library_batch_assign_extract")}?library_batch_name={library_batch_name}')
	elif request.method == 'GET':
		form = ExtractBatchToLibraryBatchForm()
		# Set name for first extraction batch. Duplicates will prompt for new name and need to be set manually. 
		# TODO this defaults to double-stranded but should also handle single-stranded
		form.initial['library_batch_name'] = f'{extract_batch_name.rsplit("_")[0]}_DS'
		
	return render(request, 'samples/batch_transition.html', { 'form': form, 
						'source_batch_name': extract_batch_name,
						'source_batch_type': 'Extract Batch',
						'new_batch_type': 'Library Batch'
						} )

@login_required
@user_passes_test(is_active_wetlab, login_url='/samples/denied', redirect_field_name=None)
def lost_lysate_update_headers(request):
	response = HttpResponse(content_type='text/csv')
	response['Content-Disposition'] = f'attachment; filename="lost_lysates.txt"'

	writer = csv.writer(response, delimiter='\t')
	# header
	writer.writerow(lost_lysate_headers)
	
	return response

@login_required
@user_passes_test(is_active_wetlab, login_url='/samples/denied', redirect_field_name=None)
def lost_lysate_update(request):
	if request.method == 'POST':
		spreadsheet_form = SpreadsheetForm(request.POST, request.FILES)
		if spreadsheet_form.is_valid():
			spreadsheet = codecs.EncodedFile(request.FILES.get('spreadsheet'), 'utf-8', file_encoding='utf-8')
			message = lost_lysate_batch_update(spreadsheet, request.user)
			message = 'Values updated. ' + message
	else:
		spreadsheet_form = SpreadsheetForm()
		message = ''
	return render(request, 'samples/spreadsheet_upload.html', { 'title': f'Lost Lysates', 'form': spreadsheet_form, 'message': message} )

@login_required
@user_passes_test(is_active_wetlab, login_url='/samples/denied', redirect_field_name=None)
def lost_lysate(request):
	lost_lysates = ExtractionBatchLayout.objects.filter(extract_batch=None).order_by('-modification_timestamp')
	
	return render(request, 'samples/lost_lysate.html', { 'title': 'Lost Lysate', 'layout_elements': lost_lysates } )
	
@login_required
@user_passes_test(is_active_wetlab, login_url='/samples/denied', redirect_field_name=None)
def library_protocols(request):
	if request.method == 'POST':
		form = LibraryProtocolForm(request.POST, user=request.user)
		if form.is_valid():
			form.save()
	elif request.method == 'GET':
		form = LibraryProtocolForm(user=request.user)
		
	library_protocols_queryset = LibraryProtocol.objects.all().order_by('-id')
	return render(request, 'samples/library_protocols.html', { 'form': form, 'library_protocols': library_protocols_queryset } )
	
@login_required
@user_passes_test(is_active_wetlab, login_url='/samples/denied', redirect_field_name=None)
def library_protocol(request):
	library_protocol_name = request.GET['library_protocol_name']
	library_protocol_instance = LibraryProtocol.objects.get(name=library_protocol_name)
	if request.method == 'POST':
		form = LibraryProtocolForm(request.POST, user=request.user, instance=library_protocol_instance)
		if form.is_valid():
			form.save()
	elif request.method == 'GET':
		form = LibraryProtocolForm(user=request.user, instance=library_protocol_instance)
		
	return render(request, 'samples/generic_form.html', { 'title': f'Library Protocol {library_protocol_name}', 'form': form, } )
	
@login_required
@user_passes_test(is_active_wetlab, login_url='/samples/denied', redirect_field_name=None)
def library_batches(request):
	if request.method == 'POST':
		form = LibraryBatchForm(request.POST, user=request.user)
		if form.is_valid():
			form.save()
	elif request.method == 'GET':
		form = LibraryBatchForm(user=request.user)
		
	library_batches_queryset = LibraryBatch.objects.all().order_by('status', '-id')
	return render(request, 'samples/library_batches.html', { 'form': form, 'library_batches': library_batches_queryset } )
	
@login_required
@user_passes_test(is_active_wetlab, login_url='/samples/denied', redirect_field_name=None)
def library_batch_assign_extract(request):
	library_batch_name = request.GET['library_batch_name']
	library_batch = LibraryBatch.objects.get(name=library_batch_name)
	if request.method == 'POST':
		library_batch_form = LibraryBatchForm(request.POST, instance=library_batch, user=request.user)
		if library_batch_form.is_valid():
			print('valid library_batch form')
			library_batch_form.save()
			
			# iterate through the checkboxes and change states
			ticked_checkboxes = request.POST.getlist('extract_checkboxes[]')
			layout_ids, extract_ids = layout_and_content_lists(ticked_checkboxes)
			library_batch.restrict_layout_elements(layout_ids, request.user)
			
			LIBRARIED = [library_batch.IN_PROGRESS, library_batch.CLOSED]
			if library_batch.status in LIBRARIED:
				library_batch.create_libraries(request.user)
				return redirect(f'{reverse("libraries_in_batch")}?library_batch_name={library_batch_name}')
		
	elif request.method == 'GET':
		library_batch_form = LibraryBatchForm(instance=library_batch, user=request.user)
		
	existing_controls = library_batch.layout_elements().filter(control_type__isnull=False)
	
	already_selected_extract_layout_elements = library_batch.layout_elements().filter(control_type=None)
	
	# count distinct extracts
	extracts = {}
	for layout_element in already_selected_extract_layout_elements:
		extracts[layout_element.extract] = True
	assigned_extracts_count = len(extracts)
	
	# count wells
	occupied_well_count, num_non_control_assignments = occupied_wells(LibraryBatchLayout.objects.filter(library_batch=library_batch))
	
	return render(request, 'samples/library_batch_assign_extract.html', { 'library_batch_name': library_batch_name, 'library_batch': library_batch, 'assigned_extracts': already_selected_extract_layout_elements, 'assigned_extracts_count': assigned_extracts_count, 'control_count': len(existing_controls), 'num_assignments': num_non_control_assignments, 'occupied_wells': occupied_well_count, 'form': library_batch_form  } )
	
@login_required
@user_passes_test(is_active_wetlab, login_url='/samples/denied', redirect_field_name=None)
def library_batch_delete(request):
	library_batch_name = request.GET['batch_name']
	try:
		library_batch = LibraryBatch.objects.get(name=library_batch_name)
		library_batch_form = LibraryBatchForm(instance=library_batch, user=request.user)
		library_batch_form.disable_fields()
	except LibraryBatch.DoesNotExist:
		return HttpResponse(f'{library_batch_name} no longer exists.')
	
	if request.method == 'POST':
		print(f'request to delete {library_batch_name}')
		library_batch.delete()
		return redirect(f'{reverse("library_batches")}')
		
	return render(request, 'samples/delete_batch.html', {'form': library_batch_form, 'batch_type': 'Library Batch', 'batch_name': library_batch_name, 'link': 'library_batches'})
	
# return comma-delimited spreadsheet version of barcodes for robot
@login_required
@user_passes_test(is_active_wetlab, login_url='/samples/denied', redirect_field_name=None)
def library_batch_barcodes_spreadsheet(request):
	library_batch_name = request.GET['library_batch_name']
	library_batch = LibraryBatch.objects.get(name=library_batch_name)
	
	response = HttpResponse(content_type='text/csv')
	response['Content-Disposition'] = f'attachment; filename="{library_batch_name}_library_batch_barcodes.csv"'

	writer = csv.writer(response, delimiter=',')
	# header
	writer.writerow(['Source', 'Destination', 'Amount'])
	robot_layout = library_batch.get_robot_layout()
	#print(robot_layout)
	for entry in robot_layout:
		writer.writerow(entry)
	return response

@login_required
@user_passes_test(is_active_wetlab, login_url='/samples/denied', redirect_field_name=None)
def library_batch_layout(request):
	try:
		library_batch_name = request.GET['library_batch_name']
	except:
		library_batch_name = request.POST['library_batch_name']
	library_batch = LibraryBatch.objects.get(name=library_batch_name)
		
	if request.method == 'POST' and request.is_ajax():
		# JSON for a well plate layout
		#print(request.body)
		layout = request.POST['layout']
		objects_map = json.loads(layout)
		#print(objects_map)
		# Cannot have more than one powder per well
		duplicate_error_message = duplicate_positions_check(objects_map)
		if duplicate_error_message is not None:
			return HttpResponseBadRequest(duplicate_error_message)
		# propagate changes to database
		update_db_layout(request.user, objects_map, library_batch.layout_elements(), 'extract', 'extract_id')
	elif request.method == 'POST':
		print('POST {library_batch_name}')
		raise ValueError('unexpected')
		
	layout_elements = library_batch.layout_elements().select_related('extract').select_related('control_type')
		
	objects_map = layout_objects_map_for_rendering(layout_elements, 'extract', 'extract_id')
		
	return render(request, 'samples/generic_layout.html', { 'layout_title': 'Extract Layout For Library Batch', 'layout_name': library_batch_name, 'rows':PLATE_ROWS, 'columns':WELL_PLATE_COLUMNS, 'objects_map': objects_map, 'allow_layout_modifications': (library_batch.status == library_batch.OPEN) } )
	
@login_required
@user_passes_test(is_active_wetlab, login_url='/samples/denied', redirect_field_name=None)
def libraries_in_batch(request):
	library_batch_name = request.GET['library_batch_name']
	library_batch = LibraryBatch.objects.get(name=library_batch_name)
	
	if request.method == 'POST':
		library_batch_form = LibraryBatchForm(request.POST, instance=library_batch, user=request.user)
		libraries_formset = LibraryFormset(request.POST, request.FILES, form_kwargs={'user': request.user})
		
		if library_batch_form.is_valid():
			library_batch_form.save()
		if libraries_formset.is_valid():
			libraries_formset.save()
		if library_batch_form.is_valid() and libraries_formset.is_valid():
			if library_batch.status == library_batch.CLOSED:
				library_batch.clean()
		if library_batch_form.is_valid():
			if library_batch.status == library_batch.OPEN:
				return redirect(f'{reverse("library_batch_assign_extract")}?library_batch_name={library_batch_name}')
		
	elif request.method == 'GET':
		library_batch_form = LibraryBatchForm(instance=library_batch, user=request.user)
		libraries_formset = LibraryFormset(queryset=Library.objects.filter(library_batch=library_batch).select_related('p5_index', 'p7_index', 'p5_barcode', 'p7_barcode').prefetch_related('librarybatchlayout').order_by('librarybatchlayout__column', 'librarybatchlayout__row', 'sample__reich_lab_id'), form_kwargs={'user': request.user})
	
	return render(request, 'samples/libraries_in_batch.html', { 'library_batch_name': library_batch_name, 'library_batch': library_batch, 'library_batch_form': library_batch_form, 'formset': libraries_formset} )
	
# return a spreadsheet version of data for offline editing
@login_required
@user_passes_test(is_active_wetlab, login_url='/samples/denied', redirect_field_name=None)
def libraries_spreadsheet(request):
	library_batch_name = request.GET['library_batch_name']
	library_batch = LibraryBatch.objects.get(name=library_batch_name)
	
	cumulative = request.GET.__contains__('cumulative')
	cumulative_str = '_cumulative' if cumulative else ''
	response = HttpResponse(content_type='text/csv')
	response['Content-Disposition'] = f'attachment; filename="{library_batch_name}_library_batch{cumulative_str}.txt"'

	writer = csv.writer(response, delimiter='\t')
	# header
	writer.writerow(LibraryBatchLayout.spreadsheet_header(cumulative))
	for layout_element in library_batch.layout_elements():
		writer.writerow(layout_element.to_spreadsheet_row(cumulative))
	return response

@login_required
@user_passes_test(is_active_wetlab, login_url='/samples/denied', redirect_field_name=None)
def libraries_spreadsheet_upload(request):
	library_batch_name = request.GET['library_batch_name']
	if request.method == 'POST':
		spreadsheet_form = SpreadsheetForm(request.POST, request.FILES)
		print(f'libraries spreadsheet {library_batch_name}')
		if spreadsheet_form.is_valid():
			spreadsheet = request.FILES.get('spreadsheet')
			library_batch = LibraryBatch.objects.get(name=library_batch_name)
			library_batch.libraries_from_spreadsheet(spreadsheet, request.user)
			message = UPDATED
	else:
		spreadsheet_form = SpreadsheetForm()
		message = ''
	return render(request, 'samples/spreadsheet_upload.html', { 'title': f'Libraries for {library_batch_name}', 'form': spreadsheet_form, 'message': message} )


MOB_LAYOUT_UPLOAD_HELP = (
	'Upload a tab-separated spreadsheet whose first row includes the columns Position and Extract. '
	'Position is the well (e.g. A1). Extract may be a Reich extract id (S…), a control_extract id, '
	'the library negative label, Contl.Positive for library positive control, or a numeric sample primary key '
	'for an external sample (use External extraction lab below). '
	'Do not use tab or newline characters inside cells.'
)


@login_required
@user_passes_test(is_active_wetlab, login_url='/samples/denied', redirect_field_name=None)
def library_batch_mob_upload(request):
	library_batch_name = request.GET['library_batch_name']
	library_batch = LibraryBatch.objects.get(name=library_batch_name)
	if library_batch.status != LibraryBatch.OPEN:
		return redirect(f'{reverse("library_batch_assign_extract")}?library_batch_name={library_batch_name}')

	if request.method == 'POST':
		form = MobLayoutUploadForm(request.POST, request.FILES)
		if form.is_valid():
			try:
				spreadsheet = request.FILES['spreadsheet']
				lab = (form.cleaned_data.get('external_extraction_lab') or '').strip() or 'Pinhasi Lab'
				library_batch.load_mob_layout(
					spreadsheet,
					request.user,
					controls=form.cleaned_data['controls'],
					rotate_controls=form.cleaned_data['rotate_controls'],
					rotate=form.cleaned_data['rotate'],
					external_extraction_lab=lab,
				)
				message = UPDATED
				form = MobLayoutUploadForm()
			except ValidationError as e:
				if getattr(e, 'error_dict', None):
					parts = []
					for k, v in e.error_dict.items():
						parts.append(f'{k}: {", ".join(str(x) for x in v)}')
					message = '; '.join(parts)
				else:
					message = '; '.join(getattr(e, 'messages', []) or [str(e)])
			except (ValueError, Library.DoesNotExist, Extract.DoesNotExist, Sample.DoesNotExist) as e:
				message = str(e)
		else:
			message = ''
	else:
		message = MOB_LAYOUT_UPLOAD_HELP
		form = MobLayoutUploadForm()

	return render(
		request,
		'samples/spreadsheet_upload.html',
		{
			'title': f'Mob layout for {library_batch_name}',
			'form': form,
			'message': message,
		},
	)

@login_required
@user_passes_test(is_active_wetlab, login_url='/samples/denied', redirect_field_name=None)
def library_batch_to_capture_batch(request):
	library_batch_name = request.GET['library_batch_name']
	library_batch = LibraryBatch.objects.get(name=library_batch_name)
	if request.method == 'POST':
		form = LibraryBatchToCaptureBatchForm(request.POST)
		if form.is_valid():
			capture_batch_name = form.cleaned_data['capture_batch_name']
			# include rotated batches following the naming pattern
			start, end = rotated_name_start_and_end(library_batch_name)
			if start and end:
				other_batches = LibraryBatch.objects.filter(name__startswith=start, name__endswith=end, status=LibraryBatch.CLOSED).exclude(name=library_batch_name)
			else:
				other_batches = LibraryBatch.objects.none()
			if len (other_batches) > 1:
				raise ValueError(f'Unexpected number of additional library batches {len(other_batches)}')
			print (f'{library_batch_name} {len(other_batches)}')
			
			library_batch.create_capture(capture_batch_name, other_batches, request.user)
			return redirect(f'{reverse("capture_batch_assign_library")}?capture_batch_name={capture_batch_name}')
	elif request.method == 'GET':
		form = LibraryBatchToCaptureBatchForm()
		# For now, manual only
		form.initial['capture_batch_name'] = f'{library_batch_name.rsplit("_")[0]}'
		
	return render(request, 'samples/batch_transition.html', { 'form': form, 
						'source_batch_name': library_batch_name,
						'source_batch_type': 'Library Batch',
						'new_batch_type': 'Capture or Shotgun Batch'
						} )
	
@login_required
@user_passes_test(is_active_wetlab, login_url='/samples/denied', redirect_field_name=None)
def capture_protocols(request):
	if request.method == 'POST':
		form = CaptureProtocolForm(request.POST, user=request.user)
		if form.is_valid():
			form.save()
	elif request.method == 'GET':
		form = CaptureProtocolForm(user=request.user)
		
	capture_protocols_queryset = CaptureProtocol.objects.all().order_by('-id')
	return render(request, 'samples/capture_protocols.html', { 'form': form, 'capture_protocols': capture_protocols_queryset } )
	
@login_required
@user_passes_test(is_active_wetlab, login_url='/samples/denied', redirect_field_name=None)
def capture_protocol(request):
	capture_protocol_name = request.GET['capture_protocol_name']
	capture_protocol_instance = CaptureProtocol.objects.get(name=capture_protocol_name)
	if request.method == 'POST':
		form = CaptureProtocolForm(request.POST, user=request.user,instance=capture_protocol_instance)
		if form.is_valid():
			form.save()
	elif request.method == 'GET':
		form = CaptureProtocolForm(instance=capture_protocol_instance, user=request.user)
		
	return render(request, 'samples/generic_form.html', { 'title': f'Capture Protocol {capture_protocol_name}', 'form': form, } )
	
@login_required
@user_passes_test(is_active_wetlab, login_url='/samples/denied', redirect_field_name=None)
def capture_batches(request):
	if request.method == 'POST':
		form = CaptureBatchForm(request.POST, user=request.user)
		if form.is_valid():
			form.save()
	elif request.method == 'GET':
		form = CaptureBatchForm(user=request.user)
		
	capture_batches_queryset = CaptureOrShotgunPlate.objects.all().order_by('status', '-id')
	return render(request, 'samples/capture_batches.html', { 'form': form, 'capture_batches': capture_batches_queryset } )
	
@login_required
@user_passes_test(is_active_wetlab, login_url='/samples/denied', redirect_field_name=None)
def capture_batch_assign_library(request):
	capture_batch_name = request.GET['capture_batch_name']
	capture_batch = CaptureOrShotgunPlate.objects.get(name=capture_batch_name)
	if request.method == 'POST':
		capture_batch_form = CaptureBatchForm(request.POST, instance=capture_batch, user=request.user)
		enable_assignments = (capture_batch.status != capture_batch.STOP)
		if capture_batch_form.is_valid():
			capture_batch_form.save()
			
			if enable_assignments:
				# iterate through the checkboxes and change states
				ticked_checkboxes = request.POST.getlist('library_checkboxes[]')
				layout_ids, extract_ids = layout_and_content_lists(ticked_checkboxes)
				capture_batch.restrict_layout_elements(layout_ids, request.user)
			
			if 'assign_plus_indices' in request.POST:
				capture_batch.assign_indices(request.user)
				
			if capture_batch.status in [capture_batch.IN_PROGRESS, capture_batch.CLOSED]:
				return redirect(f'{reverse("captures_in_batch")}?capture_batch_name={capture_batch_name}')
		
	elif request.method == 'GET':
		capture_batch_form = CaptureBatchForm(instance=capture_batch, user=request.user)
		
	existing_controls = CaptureLayout.objects.filter(capture_batch=capture_batch, control_type__isnull=False).order_by('column', 'row')
	
	already_selected_library_layout_elements = CaptureLayout.objects.filter(capture_batch=capture_batch, control_type=None).select_related('library', 'library__p5_barcode', 'library__p7_barcode', 'p5_index', 'p7_index').order_by('column', 'row', 'library__sample__reich_lab_id', 'library__extract__lysate__reich_lab_lysate_number', 'library__extract__reich_lab_extract_number', 'library__reich_lab_library_number')
	
	# count distinct libraries
	libraries = {}
	for layout_element in already_selected_library_layout_elements:
		libraries[layout_element.library] = True
	assigned_libraries_count = len(libraries)
	
	# count wells
	occupied_well_count, num_non_control_assignments = occupied_wells(CaptureLayout.objects.filter(capture_batch=capture_batch))
	
	return render(request, 'samples/capture_batch_assign_library.html', { 'capture_batch_name': capture_batch_name, 'capture_batch': capture_batch, 'assigned_libraries': already_selected_library_layout_elements, 'assigned_libraries_count': assigned_libraries_count, 'control_count': len(existing_controls), 'num_assignments': num_non_control_assignments, 'occupied_wells': occupied_well_count, 'form': capture_batch_form  } )
	
@login_required
@user_passes_test(is_active_wetlab, login_url='/samples/denied', redirect_field_name=None)
def captures_in_batch(request):
	capture_batch_name = request.GET['capture_batch_name']
	capture_batch = CaptureOrShotgunPlate.objects.get(name=capture_batch_name)
	
	if request.method == 'POST':
		form = CaptureBatchForm(request.POST, instance=capture_batch, user=request.user)
		captures_formset = CapturedLibraryFormset(request.POST, request.FILES, form_kwargs={'user': request.user})
		
		if form.is_valid():
			form.save()
			if 'assign_plus_indices' in request.POST:
				capture_batch.assign_indices(request.user)
		if captures_formset.is_valid():
			captures_formset.save()
		if form.is_valid() and capture_batch.status in [capture_batch.OPEN, capture_batch.STOP]:
				return redirect(f'{reverse("capture_batch_assign_library")}?capture_batch_name={capture_batch_name}')
		
	elif request.method == 'GET':
		form = CaptureBatchForm(instance=capture_batch, user=request.user)
		captures_formset = CapturedLibraryFormset(queryset=CaptureLayout.objects.filter(capture_batch=capture_batch).order_by('column', 'row'), form_kwargs={'user': request.user})
	
	return render(request, 'samples/captures_in_batch.html', { 'capture_batch_name': capture_batch_name, 'capture_batch': capture_batch, 'form': form, 'formset': captures_formset} )
	
@login_required
@user_passes_test(is_active_wetlab, login_url='/samples/denied', redirect_field_name=None)
def capture_batch_layout(request):
	try:
		capture_batch_name = request.GET['capture_batch_name']
	except:
		capture_batch_name = request.POST['capture_batch_name']
	capture_batch = CaptureOrShotgunPlate.objects.get(name=capture_batch_name)
		
	if request.method == 'POST' and request.is_ajax():
		# JSON for a well plate layout
		#print(request.body)
		layout = request.POST['layout']
		objects_map = json.loads(layout)
		#print(objects_map)
		# propagate changes to database
		update_db_layout(request.user, objects_map, CaptureLayout.objects.filter(capture_batch=capture_batch), 'library', 'reich_lab_library_id')
	elif request.method == 'POST':
		print('POST {capture_batch_name}')
		raise ValueError('unexpected')
		
	layout_elements = CaptureLayout.objects.filter(capture_batch=capture_batch).select_related('library').select_related('control_type').order_by('library__sample__reich_lab_id', 'library__extract__lysate__reich_lab_lysate_number', 'library__extract__reich_lab_extract_number', 'library__reich_lab_library_number')
		
	objects_map = layout_objects_map_for_rendering(layout_elements, 'library', 'reich_lab_library_id')
		
	return render(request, 'samples/generic_layout.html', { 'layout_title': 'Library Layout For Capture', 'layout_name': capture_batch_name, 'rows':PLATE_ROWS, 'columns':WELL_PLATE_COLUMNS, 'objects_map': objects_map,
	'allow_layout_modifications': True })
		#(capture_batch.status == capture_batch.OPEN) } )
		
@login_required
@user_passes_test(is_active_wetlab, login_url='/samples/denied', redirect_field_name=None)
def capture_batch_spreadsheet(request):
	capture_batch_name = request.GET['capture_batch_name']
	capture_batch = CaptureOrShotgunPlate.objects.get(name=capture_batch_name)
	
	cumulative = request.GET.__contains__('cumulative')
	cumulative_str = '_cumulative' if cumulative else ''
	response = HttpResponse(content_type='text/csv')
	response['Content-Disposition'] = f'attachment; filename="{capture_batch_name}_CaptureOrShotgunPlate{cumulative_str}.txt"'

	writer = csv.writer(response, delimiter='\t')
	# header
	writer.writerow(CaptureLayout.spreadsheet_header(False, cumulative))
	indexed_libraries = CaptureLayout.objects.filter(capture_batch=capture_batch).order_by('column', 'row', 'library__sample__reich_lab_id', 'library__extract__lysate__reich_lab_lysate_number', 'library__extract__reich_lab_extract_number', 'library__reich_lab_library_number')
	for indexed_library in indexed_libraries:
		writer.writerow(indexed_library.to_spreadsheet_row(cumulative))
	return response
	
@login_required
@user_passes_test(is_active_wetlab, login_url='/samples/denied', redirect_field_name=None)
def capture_spreadsheet_upload(request):
	capture_batch_name = request.GET['capture_batch_name']
	if request.method == 'POST':
		spreadsheet_form = SpreadsheetForm(request.POST, request.FILES)
		print(f'capture spreadsheet {capture_batch_name}')
		if spreadsheet_form.is_valid():
			spreadsheet = request.FILES.get('spreadsheet')
			capture_batch = CaptureOrShotgunPlate.objects.get(name=capture_batch_name)
			capture_batch.from_spreadsheet(spreadsheet, request.user)
			message = UPDATED
	else:
		spreadsheet_form = SpreadsheetForm()
		message = ''
	return render(request, 'samples/spreadsheet_upload.html', { 'title': f'Captures for {capture_batch_name}', 'form': spreadsheet_form, 'message': message} )
	
@login_required
@user_passes_test(is_active_wetlab, login_url='/samples/denied', redirect_field_name=None)
def capture_blob_spreadsheet_upload(request):
	message = ''
	capture_batch_name = request.GET['capture_batch_name']
	if request.method == 'POST':
		spreadsheet_form = BatchUploadForm(request.POST, request.FILES)
		print(f'capture spreadsheet {capture_batch_name}')
		if spreadsheet_form.is_valid():
			spreadsheet = request.FILES.get('spreadsheet')
			capture_batch = CaptureOrShotgunPlate.objects.get(name=capture_batch_name)
			capture_batch.blob_spreadsheet(spreadsheet, request.user)
			message = UPDATED
	else:
		spreadsheet_form = BatchUploadForm()
		message = 'Provide Library and Position columns'
		
	return render(request, 'samples/batch_load_file.html', { 'batch_type': 'Blob', 'batch_name': capture_batch_name, 'form': spreadsheet_form, 'message': message} )

@login_required
@user_passes_test(is_active_wetlab, login_url='/samples/denied', redirect_field_name=None)
def capture_batch_delete(request):
	capture_batch_name = request.GET['batch_name']
	try:
		capture_batch = CaptureOrShotgunPlate.objects.get(name=capture_batch_name)
		capture_batch_form = CaptureBatchForm(instance=capture_batch, user=request.user)
		capture_batch_form.disable_fields()
	except CaptureOrShotgunPlate.DoesNotExist:
		return HttpResponse(f'{capture_batch_name} no longer exists.')
	
	if request.method == 'POST':
		print(f'request to delete {capture_batch_name}')
		capture_batch.delete()
		return redirect(f'{reverse("capture_batches")}')
		
	return render(request, 'samples/delete_batch.html', {'form': capture_batch_form, 'batch_type': 'Capture or Shotgun Batch', 'batch_name': capture_batch_name, 'link': 'capture_batches'})
	
@login_required
@user_passes_test(is_active_wetlab, login_url='/samples/denied', redirect_field_name=None)
def capture_batch_to_sequencing_run(request):
	capture_batch_name = request.GET['capture_batch_name']
	capture_batch = CaptureOrShotgunPlate.objects.get(name=capture_batch_name)
	if request.method == 'POST':
		form = CaptureBatchToSequencingRunForm(request.POST)
		if form.is_valid():
			sequencing_run_name = form.cleaned_data['sequencing_run_name']
			capture_batch.create_sequencing_run(sequencing_run_name, request.user)
			return redirect(f'{reverse("sequencing_runs")}?sequencing_run_name={sequencing_run_name}')
	elif request.method == 'GET':
		form = CaptureBatchToSequencingRunForm()
		# For now, manual only
		form.initial['sequencing_run_name'] = f'{capture_batch_name.rsplit("_")[0]}'
		
	return render(request, 'samples/batch_transition.html', { 'form': form, 
						'source_batch_name': capture_batch_name,
						'source_batch_type': 'Capture or Shotgun Batch',
						'new_batch_type': 'Sequencing Run'
						} )
	
@login_required
@user_passes_test(is_active_wetlab, login_url='/samples/denied', redirect_field_name=None)
def sequencing_runs(request):
	if request.method == 'POST':
		form = SequencingRunForm(request.POST, user=request.user)
		if form.is_valid():
			form.save()
	elif request.method == 'GET':
		form = SequencingRunForm(user=request.user)
		
	sequencing_run_queryset = SequencingRun.objects.all().order_by('-id')
	return render(request, 'samples/sequencing_runs.html', { 'form': form, 'sequencing_runs': sequencing_run_queryset } )
	
@login_required
@user_passes_test(is_active_wetlab, login_url='/samples/denied', redirect_field_name=None)
def sequencing_run_assign_captures(request):
	sequencing_run_name = request.GET['sequencing_run_name']
	sequencing_run = SequencingRun.objects.get(name=sequencing_run_name)
	if request.method == 'POST':
		form = SequencingRunForm(request.POST, user=request.user, instance=sequencing_run)
		
		enable_assignments = sequencing_run.date_pooled is None
		if form.is_valid():
			form.save()
			
			# disable checkboxes are not in this list, so everything gets removed unless we disable changes
			if enable_assignments:
				# these are the ticked checkboxes.
				capture_or_shotgun_plate_ids = request.POST.getlist('sample_checkboxes[]')
				sequencing_run.assign_captures(capture_or_shotgun_plate_ids, request.user)
		
	elif request.method == 'GET':
		form = SequencingRunForm(user=request.user, instance=sequencing_run)
	
	# captures already assigned
	assigned_captures = sequencing_run.captures.all()
	# show captures marked as needing sequencing that have not already been assigned
	captures = CaptureOrShotgunPlate.objects.filter(needs_sequencing=True, status=CaptureOrShotgunPlate.CLOSED).annotate(sequencing_count=Count('sequencingrun')).exclude(sequencing_count__gt=0)
	
	return render(request, 'samples/sequencing_run_assign_captures.html', { 'sequencing_run_name': sequencing_run_name, 'sequencing_run': sequencing_run,  'form': form, 'assigned_captures': assigned_captures, 'unassigned_captures': captures} )
	
@login_required
@user_passes_test(is_active_wetlab, login_url='/samples/denied', redirect_field_name=None)
def sequencing_run_spreadsheet(request):
	sequencing_run_name = request.GET['sequencing_run_name']
	sequencing_run = SequencingRun.objects.get(name=sequencing_run_name)
	sequencing_run.check_index_barcode_combinations()
	
	cumulative = request.GET.__contains__('cumulative')
	cumulative_str = '_cumulative' if cumulative else ''
	response = HttpResponse(content_type='text/csv')
	response['Content-Disposition'] = f'attachment; filename="{sequencing_run_name}_ESS{cumulative_str}.txt"'

	writer = csv.writer(response, delimiter='\t')
	# header
	lines = sequencing_run.to_spreadsheet(cumulative)
	for line in lines:
		writer.writerow(line)
	return response

@login_required
@user_passes_test(is_active_wetlab, login_url='/samples/denied', redirect_field_name=None)
def sequencing_run_blob_headers(request):
	response = HttpResponse(content_type='text/csv')
	response['Content-Disposition'] = f'attachment; filename="blob_headers.txt"'

	writer = csv.writer(response, delimiter='\t')
	# header
	writer.writerow(SequencingRun.blob_headers)
	
	return response

# add capture/shotgun libraries from spreadsheet
@login_required
@user_passes_test(is_active_wetlab, login_url='/samples/denied', redirect_field_name=None)
def sequencing_run_capture_spreadsheet(request):
	sequencing_run_name = request.GET.get('name')
	sequencing_run = SequencingRun.objects.get(name=sequencing_run_name)
	if request.method == 'POST':
		spreadsheet_form = SpreadsheetForm(request.POST, request.FILES)
		if spreadsheet_form.is_valid():
			spreadsheet = codecs.EncodedFile(request.FILES.get('spreadsheet'), 'utf-8', file_encoding='utf-8')
			message = sequencing_run.add_capture_libraries(spreadsheet, request.user)
			message = 'Values updated. ' + message
	else:
		spreadsheet_form = SpreadsheetForm()
		message = ''
	return render(request, 'samples/spreadsheet_upload.html', { 'title': f'Sequencing Run Add Libraries From Capture/Shotgun', 'form': spreadsheet_form, 'message': message} )

@login_required
@user_passes_test(is_active_wetlab, login_url='/samples/denied', redirect_field_name=None)
def sequencing_run_delete(request):
	sequencing_run_name = request.GET['batch_name']
	try:
		sequencing_run = SequencingRun.objects.get(name=sequencing_run_name)
		sequencing_run_form = SequencingRunForm(instance=sequencing_run, user=request.user)
		sequencing_run_form.disable_fields()
	except CaptureOrShotgunPlate.DoesNotExist:
		return HttpResponse(f'{sequencing_run_name} no longer exists.')
	
	if request.method == 'POST':
		print(f'request to delete {sequencing_run_name}')
		sequencing_run.delete()
		return redirect(f'{reverse("sequencing_runs")}')
		
	return render(request, 'samples/delete_batch.html', {'form': sequencing_run_form, 'batch_type': 'Sequencing Run', 'batch_name': sequencing_run_name, 'link': 'sequencing_runs'})
	
@login_required
@user_passes_test(is_active_wetlab, login_url='/samples/denied', redirect_field_name=None)
def sequencing_platforms(request):
	if request.method == 'POST':
		form = SequencingPlatformForm(request.POST, user=request.user)
		if form.is_valid():
			form.save()
	elif request.method == 'GET':
		form = SequencingPlatformForm(user=request.user)
		
	sequencing_platform_queryset = SequencingPlatform.objects.all().order_by('-id')
	return render(request, 'samples/sequencing_platforms.html', { 'form': form, 'sequencing_platforms': sequencing_platform_queryset } )
	
@login_required
@user_passes_test(is_active_wetlab, login_url='/samples/denied', redirect_field_name=None)
def sequencing_platform(request):
	sequencing_platform_id = request.GET['sequencing_platform_id']
	sequencing_platform_instance = SequencingPlatform.objects.get(id=sequencing_platform_id)
	if request.method == 'POST':
		form = SequencingPlatformForm(request.POST, user=request.user, instance=sequencing_platform_instance)
		if form.is_valid():
			form.save()
	elif request.method == 'GET':
		form = SequencingPlatformForm(user=request.user, instance=sequencing_platform_instance)
		
	return render(request, 'samples/generic_form.html', { 'title': f'Sequencing Platform {str(sequencing_platform_instance)}', 'form': form, } )

@login_required
@user_passes_test(is_active_wetlab, login_url='/samples/denied', redirect_field_name=None)
def storage_all(request):
	page_number = request.GET.get('page', 1)
	page_size = request.GET.get('page_size', 25)
	whole_queue = Storage.objects.all().order_by('-id')
	paginator = Paginator(whole_queue, page_size)
	page_obj = paginator.get_page(page_number)
	page_obj.ordered = True
		
	if request.method == 'POST':
		formset =StorageFormset(request.POST, form_kwargs={'user': request.user})
		
		if formset.is_valid():
			formset.save()
		
	elif request.method == 'GET':
		formset = StorageFormset(queryset=page_obj, form_kwargs={'user': request.user})
	return render(request, 'samples/generic_formset.html', { 'title': 'Storage', 'page_obj': page_obj, 'formset': formset, 'submit_button_text': 'Update' } )
	
@login_required
@user_passes_test(is_active_wetlab, login_url='/samples/denied', redirect_field_name=None)
def setup(request):
	return render(request, 'samples/setup.html', {})
		
def logout_user(request):
	return logout_then_login(request)

@login_required
def password_changed(request):
	return render(request, 'samples/password_changed.html', {} )
	
@login_required
def denied(request):
	return render(request, 'samples/denied.html', {})

@login_required
def sample_archaeology(request):
	return render(request, 'samples/sample_archaeology.html', {})
	
@login_required
def generic_headers(request, downloaded_filename, headers_list):
	response = HttpResponse(content_type='text/csv')
	response['Content-Disposition'] = f'attachment; filename="{downloaded_filename}"'

	writer = csv.writer(response, delimiter='\t')
	# header
	writer.writerow(headers_list)
	
	return response
	
@login_required
def genetic_spreadsheet_update(request, title, spreadsheet_update_function):
	if request.method == 'POST':
		spreadsheet_form = SpreadsheetForm(request.POST, request.FILES)
		if spreadsheet_form.is_valid():
			spreadsheet = codecs.EncodedFile(request.FILES.get('spreadsheet'), 'utf-8', file_encoding='utf-8')
			message = spreadsheet_update_function(spreadsheet, request.user)
			message = 'Values updated. ' + message
	else:
		spreadsheet_form = SpreadsheetForm()
		message = ''
	return render(request, 'samples/spreadsheet_upload.html', { 'title': f'{title}', 'form': spreadsheet_form, 'message': message} )


@login_required
def sample_archaeology_update_headers(request):
	if request.method == 'POST':
		form = SampleTextEntryForm(request.POST)
		if form.is_valid():
			response = HttpResponse(content_type='text/csv')
			response['Content-Disposition'] = f'attachment; filename="sample_archaeology_update.txt"'

			writer = csv.writer(response, delimiter='\t')
			# header
			writer.writerow(sample_headers)
			for sample_str in form.cleaned_data['text'].split():
				sample = get_sample_by_anyid(sample_str)
				writer.writerow(sample_site_values(sample))
			return response
	elif request.method == 'GET':
		form = SampleTextEntryForm()
	
	return render(request, 'samples/generic_form.html', { 'title': f'Update for Sample IDs', 'form': form, 'submit_button_text': 'Get current sample info'} )

@login_required
def sample_archaeology_update(request):
	if request.method == 'POST':
		spreadsheet_form = SpreadsheetForm(request.POST, request.FILES)
		if spreadsheet_form.is_valid():
			spreadsheet = codecs.EncodedFile(request.FILES.get('spreadsheet'), 'utf-8', file_encoding='utf-8')
			message = sample_site_update(spreadsheet, request.user)
			message = 'Values updated. ' + message
	else:
		spreadsheet_form = SpreadsheetForm()
		message = ''
	return render(request, 'samples/spreadsheet_upload.html', { 'title': f'Sample Archaeology Update', 'form': spreadsheet_form, 'message': message} )
	
class SiteListView(LoginRequiredMixin, ListView):
	model = Location
	template_name = 'samples/generic_listjs.html'
	context_object_name = 'generic_list'
	
	def get_context_data(self, **kwargs):
		context = super().get_context_data(**kwargs)
		context['headers'] = ['id'] + SiteForm.Meta.fields
		context['link_header'] = 'id'
		context['link'] = 'sample_archaeology_site?site_pk'
		context['title'] = 'Sites'
		return context
		
	def get_queryset(self):
		headers = ['id'] + SiteForm.Meta.fields
		sites = Location.objects.all().order_by('site')
		return [template_headered_obj(x, headers) for x in sites]
		
class SiteCreate(LoginRequiredMixin, CreateView):
	model = Location
	form_class = SiteForm
	template_name = 'samples/generic_form.html'
	
	def get_form_kwargs(self):
		kwargs = super().get_form_kwargs()
		kwargs['user'] = self.request.user
		return kwargs

class SiteEdit(LoginRequiredMixin, UpdateView):
	model = Location
	form_class = SiteForm
	template_name = 'samples/generic_form.html'
	pk_url_kwarg = 'site_pk'
	
	def get_form_kwargs(self):
		kwargs = super().get_form_kwargs()
		kwargs['user'] = self.request.user
		return kwargs
	
@login_required
def sample_archaeology_site(request):
	primary_key = request.GET['site_pk']
	site = Location.objects.get(pk=primary_key)
	
	message = ''
	if request.method == 'POST':
		form = SiteForm(request.POST, instance=site, user=request.user)
		if form.is_valid():
			form.save()
			message = UPDATED
	elif request.method == 'GET':
		form = SiteForm(instance=site, user=request.user)
	
	return render(request, 'samples/generic_form.html', { 'title': f'Update site {site.site}', 'form': form, 'message': message } )

@login_required
def sample_archaeological_assemblage(request):
	primary_key = request.GET['archaeological_assemblage_pk']
	archaeological_assemblage = ArchaeologicalAssemblage.objects.get(pk=primary_key)
	
	message = ''
	if request.method == 'POST':
		form = ArchaeologicalAssemblageForm(request.POST, instance=archaeological_assemblage, user=request.user)
		if form.is_valid():
			form.save()
			message = UPDATED
	elif request.method == 'GET':
		form = ArchaeologicalAssemblageForm(instance=archaeological_assemblage, user=request.user)
	
	title = f'Update {get_value(archaeological_assemblage, "site", "site")} {archaeological_assemblage.burial_code}'
	return render(request, 'samples/generic_form.html', { 'title': title, 'form': form, 'message': message } )
	
@login_required
def sample_archaeology_periods(request):
	if request.method == 'POST':
		form = PeriodForm(request.POST, user=request.user)
		if form.is_valid():
			form.save()
	elif request.method == 'GET':
		form = PeriodForm(user=request.user)
	
	periods = Period.objects.all().order_by('abbreviation')
	
	return render(request, 'samples/sample_periods_or_cultures.html', {'entries' : periods, 'title' : 'Periods', 'edit_form_link': 'sample_archaeology_period', 'form': form})
	
@login_required
def sample_archaeology_period(request):
	primary_key = request.GET['pk']
	if primary_key is not None:
		period = Period.objects.get(pk=primary_key)
	
	message = ''
	if request.method == 'POST':
		form = PeriodForm(request.POST, instance=period, user=request.user)
		if form.is_valid():
			form.save()
			message = UPDATED
	elif request.method == 'GET':
		form = PeriodForm(instance=period, user=request.user)
	
	delete_link = reverse('sample_archaeology_period_delete') + f'?abbreviation={period.abbreviation}'
	return render(request, 'samples/generic_form.html', { 'title': f'Update period {period.abbreviation}', 'form': form, 'message': message, 'delete_link': delete_link} )
	
@login_required
def sample_archaeology_period_delete(request):
	abbreviation = request.GET['abbreviation']
	try:
		period = Period.objects.get(abbreviation=abbreviation)
		form = PeriodForm(instance=period, user=request.user)
		form.disable_fields()
	except Period.DoesNotExist:
		return HttpResponse(f'{abbreviation} no longer exists.')
	
	if request.method == 'POST':
		period.delete()
		return redirect(f'{reverse("sample_archaeology_periods")}')
		
	return render(request, 'samples/delete_batch.html', {'form': form, 'batch_type': 'Period', 'batch_name': abbreviation, 'cancel_link': 'sample_archaeology_periods'})
	
@login_required
def sample_archaeology_cultures(request):
	if request.method == 'POST':
		form = CultureForm(request.POST, user=request.user)
		if form.is_valid():
			form.save()
	elif request.method == 'GET':
		form = CultureForm(user=request.user)
	
	cultures = Culture.objects.all().order_by('abbreviation')
	
	return render(request, 'samples/sample_periods_or_cultures.html', {'entries' : cultures, 'title' : 'Cultures', 'edit_form_link': 'sample_archaeology_culture', 'form': form})
	
@login_required
def sample_archaeology_culture(request):
	primary_key = request.GET['pk']
	culture = Culture.objects.get(pk=primary_key)
	
	message = ''
	if request.method == 'POST':
		form = CultureForm(request.POST, instance=culture, user=request.user)
		if form.is_valid():
			form.save()
			message = UPDATED
	elif request.method == 'GET':
		form = CultureForm(instance=culture, user=request.user)
	
	delete_link = reverse('sample_archaeology_culture_delete') + f'?abbreviation={culture.abbreviation}'
	return render(request, 'samples/generic_form.html', { 'title': f'Update culture {culture.abbreviation}', 'form': form, 'message': message, 'delete_link': delete_link } )

@login_required
def sample_archaeology_culture_delete(request):
	abbreviation = request.GET['abbreviation']
	try:
		culture = Culture.objects.get(abbreviation=abbreviation)
		form = CultureForm(instance=culture, user=request.user)
		form.disable_fields()
	except CultureForm.DoesNotExist:
		return HttpResponse(f'{abbreviation} no longer exists.')
	
	if request.method == 'POST':
		culture.delete()
		return redirect(f'{reverse("sample_archaeology_cultures")}')
		
	return render(request, 'samples/delete_batch.html', {'form': form, 'batch_type': 'Culture', 'batch_name': abbreviation, 'cancel_link': reverse('sample_archaeology_cultures')})
	
@login_required
def sample_edit(request):
	sample_id = request.GET.get('reich_lab_id', None)
	if sample_id:
		sample = Sample.objects.get(reich_lab_id=sample_id)
		title = f'Sample S{sample_id}'
	else:
		external_id = request.GET.get('external_id')
		sample = Sample.objects.get(external_id=external_id)
		title = f'Sample {external_id}'
		
	message = ''
	if request.method == 'POST':
		form = SampleForm(request.POST, instance=sample, user=request.user)
		if form.is_valid():
			form.save()
			form.save_m2m()
			message = UPDATED
	elif request.method == 'GET':
		form = SampleForm(instance=sample, user=request.user)
		
	return render(request, 'samples/generic_form.html', { 'title': title, 'form': form, 'message': message} )
	
@login_required
def sample_archaeology_anno(request):
	if request.method == 'POST':
		form = GeneticIDTextEntryForm(request.POST)
		if form.is_valid():
			response = HttpResponse(content_type='text/csv')
			response['Content-Disposition'] = f'attachment; filename="anno.txt"'

			writer = csv.writer(response, delimiter='\t')
			headers = genetic_analysis_anno_headers()
			writer.writerow(headers)
			for genetic_id in form.cleaned_data['text'].split():
				writer.writerow([genetic_id_anno(genetic_id)[h] for h in headers])
			
			return response
	elif request.method == 'GET':
		form = GeneticIDTextEntryForm()
	
	return render(request, 'samples/generic_form.html', { 'title': f'Anno info for Sample IDs', 'form': form, 'submit_button_text': 'Anno file'} )

@login_required
def publication(request):
	primary_key = request.GET['pk']
	if primary_key is not None:
		pub = Publication.objects.get(pk=primary_key)
		
	message = ''
	if request.method == 'POST':
		form = PublicationForm(request.POST, instance=pub, user=request.user)
		if form.is_valid():
			form.save()
			message = UPDATED
	elif request.method == 'GET':
		form = PublicationForm(user=request.user, instance=pub)
	
	return render(request, 'samples/generic_form.html', {'title' : 'Ancient DNA Publications', 'form': form, 'message': message })
	
@login_required
def publication_update_headers(request):
	response = HttpResponse(content_type='text/csv')
	response['Content-Disposition'] = f'attachment; filename="publications_update.txt"'

	writer = csv.writer(response, delimiter='\t')
	# header
	writer.writerow(publication_headers)
	
	return response
	
@login_required
def publication_update(request):
	if request.method == 'POST':
		spreadsheet_form = SpreadsheetForm(request.POST, request.FILES)
		if spreadsheet_form.is_valid():
			spreadsheet = codecs.EncodedFile(request.FILES.get('spreadsheet'), 'utf-8', file_encoding='utf-8')
			message = publication_batch_update(spreadsheet, request.user)
			message = 'Values updated. ' + message
	else:
		spreadsheet_form = SpreadsheetForm()
		message = ''
	return render(request, 'samples/spreadsheet_upload.html', { 'title': f'Publications Update', 'form': spreadsheet_form, 'message': message} )
	
@login_required
def publications(request):
	if request.method == 'POST':
		form = PublicationForm(request.POST, user=request.user)
		if form.is_valid():
			form.save()
	elif request.method == 'GET':
		form = PublicationForm(user=request.user)
	
	publications = Publication.objects.all().order_by('-year', 'first_author')
	
	return render(request, 'samples/publications.html', {'publications' : publications, 'title' : 'Ancient DNA Publications', 'form': form, 'edit_form_link': 'publication'})
	
@login_required
def publication_types(request):
	if request.method == 'POST':
		form = PublicationTypeForm(request.POST, user=request.user)
		if form.is_valid():
			form.save()
	elif request.method == 'GET':
		form = PublicationTypeForm(user=request.user)
	
	publication_types = PublicationType.objects.all().order_by('category')
	
	return render(request, 'samples/generic_category.html', {'entries' : publication_types, 'title' : 'Publication Categories', 'form': form})
	
@login_required
def publication_sample_update_headers(request):
	response = HttpResponse(content_type='text/csv')
	response['Content-Disposition'] = f'attachment; filename="publication_sample_update.txt"'

	writer = csv.writer(response, delimiter='\t')
	# header
	writer.writerow(publication_sample_assign_headers)
	
	return response

# assign samples to publications
@login_required
def publication_sample_update(request):
	if request.method == 'POST':
		spreadsheet_form = SpreadsheetForm(request.POST, request.FILES)
		if spreadsheet_form.is_valid():
			spreadsheet = codecs.EncodedFile(request.FILES.get('spreadsheet'), 'utf-8', file_encoding='utf-8')
			message = publication_sample_assign(spreadsheet, request.user)
			message = 'Values updated. ' + message
	else:
		spreadsheet_form = SpreadsheetForm()
		message = ''
	return render(request, 'samples/spreadsheet_upload.html', { 'title': f'Assign Samples to Publications', 'form': spreadsheet_form, 'message': message} )

@login_required
def collaborator_update(request):
	primary_key = request.GET['id']
	collaborator = Collaborator.objects.get(pk=primary_key)
	
	message = ''
	if request.method == 'POST':
		form = CollaboratorForm(request.POST, instance=collaborator, user=request.user)
		if form.is_valid():
			form.save()
			message = UPDATED
	elif request.method == 'GET':
		form = CollaboratorForm(instance=collaborator, user=request.user)
	
	return render(request, 'samples/generic_form.html', { 'title': f'Update Collaborator', 'form': form, 'message': message } )

@login_required
def collaborators(request):
	if request.method == 'POST':
		form = CollaboratorForm(request.POST, user=request.user)
		if form.is_valid():
			form.save()
	elif request.method == 'GET':
		form = CollaboratorForm(user=request.user)
	headers = ['id'] + CollaboratorForm.Meta.fields
	collaborators = [template_headered_obj(x, headers) for x in Collaborator.objects.all().order_by('last_name')]
	link_header = 'id'
	link = 'collaborator_update?id'
	
	return render(request, 'samples/generic_listjs.html', {'generic_list' : collaborators, 'title': 'Collaborators', 'headers': headers, 'link_header': link_header, 'link': link, 'form': form})

@login_required
def genetic_analysis_new_headers(request):
	return generic_headers(request, 'genetic_analysis_new.txt', genetic_analysis_headers)

@login_required
def genetic_analysis_new(request):
	if request.method == 'POST':
		spreadsheet_form = SpreadsheetForm(request.POST, request.FILES)
		if spreadsheet_form.is_valid():
			spreadsheet = codecs.EncodedFile(request.FILES.get('spreadsheet'), 'utf-8', file_encoding='utf-8')
			message = genetic_analysis_setup(spreadsheet, request.user)
			message = 'Values updated. ' + message
	else:
		spreadsheet_form = SpreadsheetForm()
		message = ''
	return render(request, 'samples/spreadsheet_upload.html', { 'title': f'New Genetic Analyses', 'form': spreadsheet_form, 'message': message} )

@login_required
def genetic_analysis_assessment_update_headers(request):
	return generic_headers(request, 'genetic_analysis_assessment_update.txt', genetic_analysis_assessment_headers)

@login_required
def genetic_analysis_assessment_update(request):
	return genetic_spreadsheet_update(request, 'Update Genetic Analysis Assessments', genetic_analysis_assessment_intake_update)
