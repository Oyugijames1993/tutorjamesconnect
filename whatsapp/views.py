from django.shortcuts import render

import os

from django.http import HttpResponse
from django.views.decorators.csrf import csrf_exempt


@csrf_exempt
def whatsapp_webhook(request):
    if request.method == 'GET':
        mode = request.GET.get('hub.mode')
        token = request.GET.get('hub.verify_token')
        challenge = request.GET.get('hub.challenge')

        verify_token = os.environ.get('WHATSAPP_VERIFY_TOKEN')

        if mode == 'subscribe' and token == verify_token:
            return HttpResponse(challenge, status=200)

        return HttpResponse('Verification failed', status=403)

    return HttpResponse('Method not allowed', status=405)
