import os
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'garmin_dashboard.settings')
import django
django.setup()
from dashboard.signals import link_runs_to_block, training_block_saved
print('OK')
