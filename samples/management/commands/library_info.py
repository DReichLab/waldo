from django.core.management.base import BaseCommand, CommandError
from django.conf import settings
from django.db import transaction
from samples.models import Library, LibraryBatchLayout, get_value

class Command(BaseCommand):
	help = 'Inspect barcodes for a library'
	
	def add_arguments(self, parser):
		pass
		
	def handle(self, *args, **options):
		for library in Library.objects.all():
			library_id = library.reich_lab_library_id
			library_batch = get_value(library, 'library_batch', 'name')
			try:
				position = str(LibraryBatchLayout.objects.get(library=library, library_batch=library.library_batch))
			except LibraryBatchLayout.DoesNotExist:
				position = ''

			fluidx = get_value(library, 'fluidx_barcode')

			i5_label = get_value(library, 'p5_index', 'label')
			i5_sequence = get_value(library, 'p5_index', 'sequence')
			i7_label = get_value(library, 'p7_index', 'label')
			i7_sequence = get_value(library, 'p7_index', 'sequence')
			p5_label = get_value(library, 'p5_barcode', 'label')
			p5_sequence = get_value(library, 'p5_barcode', 'sequence')
			p7_label = get_value(library, 'p7_barcode', 'label')
			p7_sequence = get_value(library, 'p7_barcode', 'sequence')
			self.stdout.write('\t'.join(str(x) for x in [library_id, library_batch, position, fluidx, i5_label, i5_sequence, i7_label, i7_sequence, p5_label, p5_sequence, p7_label, p7_sequence]))
