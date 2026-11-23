
import os
import json
import logging

from django.http import HttpResponse, JsonResponse
from django.views.decorators.csrf import csrf_exempt

logger = logging.getLogger(__name__)


@csrf_exempt
def whatsapp_webhook(request):

    # STEP 1: Meta webhook verification
    if request.method == 'GET':

        mode = request.GET.get('hub.mode')
        token = request.GET.get('hub.verify_token')
        challenge = request.GET.get('hub.challenge')

        verify_token = os.environ.get('WHATSAPP_VERIFY_TOKEN')

        if mode == 'subscribe' and token == verify_token:
            return HttpResponse(challenge, status=200)

        return HttpResponse('Verification failed', status=403)

    # STEP 2: Receive incoming WhatsApp messages
    elif request.method == 'POST':

        try:
            payload = json.loads(request.body.decode('utf-8'))

        except (json.JSONDecodeError, UnicodeDecodeError):
            return JsonResponse(
                {'status': 'invalid JSON'},
                status=400
            )

        logger.info("WhatsApp webhook event received.")

        # STEP 3: Extract incoming messages
        for entry in payload.get('entry', []):

            for change in entry.get('changes', []):

                value = change.get('value', {})

                messages = value.get('messages', [])

                for message in messages:

                    sender = message.get('from')
                    message_type = message.get('type')

                    logger.info(
                        "Incoming WhatsApp message: type=%s",
                        message_type
                    )

                    # Message processing will be connected here.
                    # We will next connect this to TutorJamesConnect.

        # STEP 4: Acknowledge receipt to Meta
        return JsonResponse({'status': 'received'}, status=200)

    return HttpResponse('Method not allowed', status=405)

