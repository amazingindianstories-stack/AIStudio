"""Paid-generation reservation and single-submit guard, with Nano Banana 3's in-claim unbilled busy retries.

Ported from the production launcher overlay. The database schema it calls
(``goal4_preview_paid_budget``: ``reserve``/``transition``/``registered`` plus
row-level security that lets the worker role see only registered rows) is
already applied in production, so the API must register every new paid job
and the worker must claim each attempt and each provider POST exactly once.

Configured by ``settings.VEEVEE_PAID_GUARD`` and off when it is unset. The
guarded public names (``enqueue.persist``, ``executor.execute_admitted``,
``upscale_submission.submit_claimed_upscale``, ``audio_submission``'s
``persist_audio_intent`` and ``transcribe_claimed``, and
``apps.integrations.transport.HttpTransport.request``) call into this module;
no credentials or database access happen on import.
"""
import json,hashlib,threading,re,math,copy,base64
LIMITED_SCOPE='GOAL4_EXISTING_GREEN_PREVIEW_NEW_IMAGE_AND_SEEDANCE_PAID_ONLY'
UNLIMITED_SCOPE='GOAL4_EXISTING_GREEN_PREVIEW_UNLIMITED_NEW_IMAGE_AND_SEEDANCE_20_25_PAID_ONLY'
SCOPE=LIMITED_SCOPE;SCHEMA='goal4_preview_paid_budget';CAP=2000
STATE=threading.local()
def require(v,m='Paid Preview budget guard rejected'):
 if not v:raise ValueError(m)
def fingerprint(v):return hashlib.sha256(json.dumps(v,sort_keys=True,separators=(',',':'),default=str).encode()).hexdigest()
def execution_contract(item):
 names=('id','user_id','kind','model','duration','resolution','generate_audio','draft_mode','draft_task_id','bitrate_mode','video_task_mode','aspect_ratio','prompt','submission_input','reference_images','reference_videos','reference_audios','continuation_frame_url','last_frame_url','project_id','folder_id','track_characters','width','height')
 return {n:getattr(item,n,None) for n in names}
def quote_for(contract,config):
 if config['approved_scope']==UNLIMITED_SCOPE:
  require(config.get('unlimited_new_jobs') is True,'Unlimited new-job authority required')
  # Seedance draft finals are admitted (owner decision 2026-10-13); the worker
  # still claims exactly one submission for the new final row.
  draft_final=bool(contract['draft_task_id']) and contract['kind']=='video'
  require(contract['user_id'] is not None and (not contract['draft_task_id'] or draft_final),'New authenticated initial jobs only')
  if contract['kind']=='audio':
   return audio_quote(contract)
  if contract['kind']=='text':
   return text_quote(contract)
  from apps.generation.model_registry import model_definition
  definition=model_definition(contract['model']) or {};provider=definition.get('provider')
  if provider=='magnific':
   return magnific_quote(contract)
  if provider=='kling':
   return kling_quote(contract,definition)
  if provider=='openai':
   return openai_quote(contract,definition)
  if contract['kind']=='image':
   require(provider in ('gemini','seedream'),'Only configured Gemini or Seedream image providers authorized')
   # Each Gemini image model is pinned to its own generateContent endpoint (registry model code).
   from apps.generation.providers import gemini
   endpoint=gemini.endpoint(contract['model'], streaming=contract.get('resolution')=='8K') if provider=='gemini' else 'https://ark.ap-southeast.bytepluses.com/api/v3/images/generations'
   if (contract.get('submission_input') or {}).get('interactionSession'):
    from apps.generation.providers import omni
    require(definition.get('id')=='nano-banana-3','Only NB3 image sessions authorized')
    session=contract.get('submission_input') or {}
    previous={'previous_interaction_id':[None]}
    if session.get('threadParentId'):
     from apps.generation.models import Generation
     parent=Generation.objects.filter(pk=session['threadParentId'],user_id=contract['user_id'],image_thread_id=session.get('threadId')).first()
     require(parent is not None and (session.get('threadSeed') or parent.task_id),'Missing authorized parent interaction')
     previous={'previous_interaction_id':[None if session.get('threadSeed') else parent.task_id]}
    return {'maximum_cents':0,'pricing_status':'UNLIMITED_NEW_JOB_REGISTRATION_NOT_PRICE_GATE',
     'allowed_paid_endpoints':[omni.build_endpoint()],
     'provider_payload_allowed_values':{'model':['gemini-nano-banana-3'],'background':[True],'store':[True],
      'response_format.0.type':['image'],'response_format.0.delivery':['inline'],**previous}}
   return {'maximum_cents':0,'pricing_status':'UNLIMITED_NEW_JOB_REGISTRATION_NOT_PRICE_GATE','allowed_paid_endpoints':[endpoint],'provider_payload_allowed_values':{}}
  if contract['kind']=='video' and provider=='omnihuman':
   return omnihuman_quote(contract)
  if contract['kind']=='video' and provider=='omni':
   return omni_quote(contract)
  require(contract['kind']=='video' and definition.get('id') in ('seedance','seedance-25'),'Only Seedance 2.0 or 2.5 video authorized')
  return {'maximum_cents':0,'pricing_status':'UNLIMITED_NEW_JOB_REGISTRATION_NOT_PRICE_GATE','allowed_paid_endpoints':['https://ark.ap-southeast.bytepluses.com/api/v3/contents/generations/tasks'],'provider_payload_allowed_values':{'output_format':['mov']} if definition.get('id')=='seedance-25' else {}}
 require(config['approved_scope']==SCOPE and config['maximum_total_cents']==CAP)
 quotes=config['reviewed_maximum_quotes'];quote=copy.deepcopy(quotes.get(contract['model']));require(quote is not None,'No verified maximum charge quote for this model')
 if quote['pricing_status']=='OPERATOR_CONSERVATIVE_RESERVATION_NOT_HARD_CAP':
  require(config.get('operator_budget_uncertainty_accepted') is True,'Operator budget uncertainty not authorized')
 else:require(quote['maximum_charge_verified'] is True and quote['pricing_status']=='VERIFIED_PROVIDER_MAXIMUM_NOT_ESTIMATE','Missing reviewed charge basis')
 if quote.get('reservation_formula')=='seedance_current_token_estimate_times_two_floor_300':
  require(type(contract.get('duration')) is int and 3<=contract['duration']<=15,'Unpriced Seedance duration')
  require(contract.get('resolution') in ('480p','720p','1080p','4k'),'Unpriced Seedance resolution')
  video_input=bool(contract.get('reference_videos'));estimate=seedance_token_estimate(contract['duration'],contract['resolution'],video_input)
  quote['maximum_cents']=max(300,math.ceil(estimate*2));quote['operator_estimate_cents']=math.ceil(estimate);quote['operator_reference_seconds_reserved']=30 if video_input else 0
 require(type(quote['maximum_cents']) is int and 0<quote['maximum_cents']<=CAP,'Conservative paid reservation exceeds the twenty dollar budget; requested quality was preserved')
 require(re.fullmatch('[a-f0-9]{64}',quote['pricing_evidence_sha256']) is not None)
 for name,values in quote['allowed_input_values'].items():require(contract.get(name) in values,'Request outside priced maximum contract')
 require(contract['kind'] in ('image','video') and contract['user_id'] is not None and not contract['draft_task_id'],'New authenticated generation only; finalization separately held')
 if contract['kind']=='video':require(quote.get('provider_payload_allowed_values',{}).get('output_format')==['mov'],'Native MOV payload guard required')
 return quote
def seedance_token_estimate(duration,resolution,video_input):
 """Current Seedance 2.5 token cost estimate in cents; a reference clip reserves 30 more seconds."""
 if resolution=='4k':
  from apps.generation.provider_cost import seedance_estimate
  return seedance_estimate('Seedance 2.5',resolution='4k',duration=duration,ratio=None,video_input=video_input)
 pixels={'480p':864*480,'720p':1440*810,'1080p':2560*1440}[resolution];seconds=duration+(30 if video_input else 0)
 rate=(7.0 if video_input else 11.7) if resolution=='1080p' else (6.4 if video_input else 10.7)
 return pixels*24*seconds/1024/1000000*rate*100
def seedance_reservation_cents(duration,resolution,video_input):
 """seedance_current_token_estimate_times_two_floor_300: the conservative booking for one Seedance 2.5 job."""
 return max(300,math.ceil(seedance_token_estimate(duration,resolution,video_input)*2))
def omnihuman_quote(contract):
 from apps.generation.availability import switched_on
 from apps.generation.providers import omnihuman
 require(switched_on('omnihuman'),'OmniHuman is not enabled')
 require(contract['kind']=='video' and not contract.get('draft_task_id'),'New OmniHuman generation only')
 require(type(contract.get('duration')) is int and 4<=contract['duration']<=300,'OmniHuman audio must be 4-300 seconds')
 return {'maximum_cents':0,'pricing_status':'UNLIMITED_NEW_JOB_REGISTRATION_NOT_PRICE_GATE',
  'allowed_paid_endpoints':[omnihuman.endpoint(omnihuman.SUBMIT)],
  'provider_payload_allowed_values':{'req_key':[omnihuman.REQ_KEY]}}

def omni_quote(contract):
 """Gemini Omni Flash 1.2 (VEEVEE_GEMINI_OMNI, unlimited scope only): the one Interactions create endpoint, with the
 model code and this job's own ratio, size and length pinned in the payload. Retired Omni models are refused."""
 from apps.generation.availability import switched_on
 from apps.generation.model_registry import capability,provider_model_id
 from apps.generation.providers import omni
 require(switched_on('omni'),'Gemini Omni Flash 1.2 is not enabled')
 model=omni.submission_model(contract['model'])
 require(not contract['draft_task_id'],'New Omni generation only')
 for field,key in (('resolution','resolutions'),('duration','durations'),('aspect_ratio','aspectRatios')):
  require(contract.get(field) in capability(model['id'],key,[]),'Request outside the Omni contract')
 return {'maximum_cents':0,'pricing_status':'UNLIMITED_NEW_JOB_REGISTRATION_NOT_PRICE_GATE','allowed_paid_endpoints':[omni.build_endpoint()],
  'provider_payload_allowed_values':{'model':[provider_model_id(model['id'],{})],'background':[True],'response_format.0.type':['video'],
   'response_format.0.delivery':['inline'],'response_format.0.aspect_ratio':[contract['aspect_ratio']],
   'response_format.0.resolution':[contract['resolution']],'response_format.0.duration':[str(contract['duration'])+'s']}}
def kling_quote(contract,definition):
 """Kling Image 3.0 / 2.1 (VEEVEE_KLING, unlimited scope only): the one create endpoint on the configured Kling host,
 with this job's registry model code, a single image and its own ratio and size pinned in the payload."""
 from apps.generation.availability import switched_on
 from apps.generation.providers import kling
 require(switched_on('kling'),definition['name']+' is not enabled. Choose another image model.')
 require(contract['kind']=='image' and not contract['draft_task_id'],'New Kling image generation only')
 resolution=contract.get('resolution') or '1K';aspect=contract.get('aspect_ratio') or '1:1'
 capabilities=definition.get('capabilities') or {}
 require(resolution in capabilities.get('resolutions',[]) and aspect in capabilities.get('aspectRatios',[]),'Request outside the Kling contract')
 try:endpoint=kling.create_url()
 except RuntimeError as error:raise ValueError(str(error)) from error
 return {'maximum_cents':0,'pricing_status':'UNLIMITED_NEW_JOB_REGISTRATION_NOT_PRICE_GATE','allowed_paid_endpoints':[endpoint],
  'provider_payload_allowed_values':{'model_name':[definition['providerModelId']],'n':[1],'aspect_ratio':[aspect],'resolution':[resolution.lower()]}}
def openai_quote(contract,definition):
 """GPT Image (VEEVEE_OPENAI_IMAGE, unlimited scope only): the Images API generations or edits endpoint, with this
 job's pinned model string, a single image, its own size from the registry table, its own stored quality and background, and PNG output pinned in the payload."""
 from apps.generation.availability import switched_on
 from apps.generation.providers import openai_image
 require(switched_on('openai'),definition['name']+' is not enabled. Choose another image model.')
 require(contract['kind']=='image' and not contract['draft_task_id'],'New OpenAI image generation only')
 resolution=contract.get('resolution') or '1K';aspect=contract.get('aspect_ratio') or '1:1'
 require(resolution in ((definition.get('capabilities') or {}).get('imageSizes') or {}).get(aspect,{}),'Request outside the OpenAI contract')
 try:options=openai_image.request_options(contract['model'],contract.get('submission_input'))
 except ValueError:raise ValueError('Request outside the OpenAI contract') from None
 return {'maximum_cents':0,'pricing_status':'UNLIMITED_NEW_JOB_REGISTRATION_NOT_PRICE_GATE',
  'allowed_paid_endpoints':[openai_image.GENERATIONS_URL,openai_image.EDITS_URL],
  'provider_payload_allowed_values':{'model':[definition['providerModelId']],'n':[1],'size':[openai_image.image_size(resolution,aspect,contract['model'])],
   'quality':[options['quality']],'background':[options['background']],'output_format':[openai_image.OUTPUT_FORMAT]}}
def audio_quote(contract):
 """Audio transcription (unlimited scope only): one generateContent call on the configured transcription model,
 for this job's own immutable snapshot. The exact request body is checked by audio_payload_matches."""
 from django.conf import settings
 from apps.media.audio import transcription_endpoint
 from apps.media.audio_inputs import AUDIO_EXTENSIONS,MAX_AUDIO_BYTES
 model=getattr(settings,'AUDIO_TRANSCRIPTION_MODEL',None);value=contract.get('submission_input')
 require(not contract['draft_task_id'] and isinstance(value,dict) and type(value.get('version')) is int and value['version']==2
  and value.get('operation')=='audio-transcription','New audio transcription only')
 require(isinstance(model,str) and re.fullmatch(r'gemini-[a-z0-9.-]{1,60}',model) is not None and value.get('model')==model
  and contract['model']==f'Gemini ({model})','Audio transcription outside the configured model')
 require(value.get('mimeType') in AUDIO_EXTENSIONS and type(value.get('byteLength')) is int and 0<=value['byteLength']<=MAX_AUDIO_BYTES
  and isinstance(value.get('sha256'),str) and re.fullmatch('[a-f0-9]{64}',value['sha256']) is not None,'Audio input outside the transcription contract')
 return {'maximum_cents':0,'pricing_status':'UNLIMITED_NEW_JOB_REGISTRATION_NOT_PRICE_GATE','allowed_paid_endpoints':[transcription_endpoint(model)],'provider_payload_allowed_values':{}}
def audio_payload_matches(body,contract):
 """Exactly the transcription request for this job: its own snapshot bytes and MIME, the fixed prompt, nothing else."""
 from apps.media.audio import TRANSCRIPTION_PROMPT
 value=contract['submission_input']
 try:
  (content,)=body['contents'];inline,text=content['parts'];data=inline['inlineData']
  decoded=base64.b64decode(data['data'],validate=True)
 except (KeyError,TypeError,ValueError):return False
 return (set(body)=={'contents','generationConfig'} and body['generationConfig']=={'temperature':0.1}
  and set(content)=={'role','parts'} and content['role']=='user' and set(inline)=={'inlineData'} and set(data)=={'mimeType','data'}
  and data['mimeType']==value['mimeType'] and text=={'text':TRANSCRIPTION_PROMPT}
  and len(decoded)==value['byteLength'] and hashlib.sha256(decoded).hexdigest()==value['sha256'])
def text_quote(contract):
 """Board AI text (unlimited scope only): one generateContent call on the job's own Gemini model, for its own stored
 conversation. The exact request body is checked by text_payload_matches."""
 from apps.agents.board import MODEL_CODE,is_board_input
 from apps.agents.llm import agent_endpoint
 value=contract.get('submission_input')
 require(not contract['draft_task_id'] and is_board_input(value),'New board text job only')
 model=value.get('model')
 require(isinstance(model,str) and MODEL_CODE.fullmatch(model) is not None and contract['model']==f'Gemini ({model})','Board text outside its Gemini model')
 return {'maximum_cents':0,'pricing_status':'UNLIMITED_NEW_JOB_REGISTRATION_NOT_PRICE_GATE','allowed_paid_endpoints':[agent_endpoint(model)],'provider_payload_allowed_values':{}}
def text_payload_matches(body,contract):
 """Exactly the board text request for this job: its own stored turns under its format's prompt, schema and config."""
 from apps.agents.board import build_body
 from apps.agents.llm import board_payload_allowed
 try:expected=build_body(contract['submission_input'])
 except ValueError:return False
 return board_payload_allowed(body) and body==expected
def magnific_quote(contract):
 """Magnific upscales (VEEVEE_MAGNIFIC_UPSCALE): one exact create endpoint per model."""
 from apps.generation.availability import switched_on
 from apps.generation.providers import magnific
 require(switched_on('magnific'),'Magnific upscaling is not enabled')
 require(not contract['draft_task_id'] and isinstance(contract.get('submission_input'),dict),'New Magnific upscale only')
 if contract['kind']=='image':
  require(contract['model'] in magnific.MODELS,'Unknown Magnific image model')
  endpoint={'creative':'/v1/ai/image-upscaler','precision-v1':'/v1/ai/image-upscaler-precision','precision-v2':'/v1/ai/image-upscaler-precision-v2'}[magnific.resolve_variant(contract['model'])]
  return {'maximum_cents':0,'pricing_status':'UNLIMITED_NEW_JOB_REGISTRATION_NOT_PRICE_GATE','allowed_paid_endpoints':[magnific.BASE_URL+endpoint],'provider_payload_allowed_values':{}}
 require(contract['kind']=='video' and contract['model'] in magnific.VIDEO_MODELS,'Unknown Magnific video model')
 allowed={} if contract['model']=='Magnific Video Topaz' else {'output_format':list(magnific.VIDEO_OUTPUT_FORMATS)}
 return {'maximum_cents':0,'pricing_status':'UNLIMITED_NEW_JOB_REGISTRATION_NOT_PRICE_GATE','allowed_paid_endpoints':[magnific.video_create_url(contract['model'])],'provider_payload_allowed_values':allowed}
def operator_quotes(pricing_evidence_sha256):
 from apps.integrations import google_genai
 base={'pricing_status':'OPERATOR_CONSERVATIVE_RESERVATION_NOT_HARD_CAP','pricing_evidence_sha256':pricing_evidence_sha256,'maximum_charge_verified':False}
 image={**base,'maximum_cents':600,'allowed_input_values':{'kind':['image'],'resolution':['1K','2K','4K']},'allowed_paid_endpoints':[google_genai.model_url('gemini-3-pro-image')],'provider_payload_allowed_values':{'generationConfig.candidateCount':[1]},'provider_payload_numeric_maxima':{'generationConfig.maxOutputTokens':32768}}
 image_21={**image,'allowed_paid_endpoints':[google_genai.model_url('gemini-nano-banana-2.1')]}
 image_3={**image,'allowed_paid_endpoints':[google_genai.model_url('gemini-nano-banana-3')]}
 video={**base,'maximum_cents':300,'reservation_formula':'seedance_current_token_estimate_times_two_floor_300','allowed_input_values':{'kind':['video'],'resolution':['480p','720p','1080p']},'allowed_paid_endpoints':['https://ark.ap-southeast.bytepluses.com/api/v3/contents/generations/tasks'],'provider_payload_allowed_values':{'model':['dreamina-seedance-2-5-260628'],'output_format':['mov']},'provider_payload_numeric_maxima':{'duration':15}}
 return {'nano-banana-pro':image,'Nano Banana Pro':image,'nano-banana-2-1':image_21,'Nano Banana 2.1':image_21,'nano-banana-3':image_3,'Nano Banana 3':image_3,'seedance-25':video,'Seedance 2.5':video}

def configured():
 """settings.VEEVEE_PAID_GUARD (constant per process), or None when the guard is off."""
 from django.conf import settings
 return getattr(settings,'VEEVEE_PAID_GUARD',None)
def enabled():return bool(configured())
def validate(config):
 """Startup check, run by config.settings.base whenever VEEVEE_PAID_GUARD is set."""
 require(config['approved_scope'] in (LIMITED_SCOPE,UNLIMITED_SCOPE))
 unlimited=config['approved_scope']==UNLIMITED_SCOPE
 require(config.get('unlimited_new_jobs') is True if unlimited else config['maximum_total_cents']==CAP)
class PaidBudgetHold(ValueError):
 """The guard refused to register a new paid job, so nothing was created and no provider was called.

 The web API answers it as 409 PREVIEW_PAID_BUDGET_HOLD through wrap_wsgi, which reads STATE.api_error;
 other callers map the exception itself."""
 code='PREVIEW_PAID_BUDGET_HOLD'
def hold(message):
 STATE.api_error=message
 return PaidBudgetHold(message)
def register(row):
 from django.db import connection
 row.refresh_from_db();contract=execution_contract(row)
 try:quote=quote_for(contract,configured())
 except ValueError as error:raise hold(str(error)) from error
 try:
  with connection.cursor() as cursor:cursor.execute('SELECT goal4_preview_paid_budget.reserve(%s,%s,%s,%s,%s)',[row.id,row.user_id,quote['maximum_cents'],fingerprint(quote),fingerprint(contract)])
 except Exception as error:raise hold('Paid Preview budget unavailable or exhausted; no provider submission occurred.') from error
 return row
def persist(create,item):
 """enqueue.persist: the new row is registered in the paid ledger in the transaction that creates it."""
 from django.db import transaction
 with transaction.atomic():return register(create(item))
def persist_audio(create,fields):
 # The audio view creates its intent directly; register it in the same transaction as enqueue.persist does.
 from django.db import transaction
 with transaction.atomic():return register(create(fields))
def claim_attempt(item,contract):
 from django.db import connection
 require(connection.get_autocommit(),'Paid one-shot transition must commit before provider I/O')
 with connection.cursor() as cursor:cursor.execute('SELECT goal4_preview_paid_budget.transition(%s,%s,%s,%s)',[item.id,fingerprint(contract),'RESERVED','ATTEMPTING'])
def execute(run,item,**kwargs):
 """executor.execute_admitted: one RESERVED->ATTEMPTING claim, then provider POSTs only inside it."""
 contract=execution_contract(item);quote=quote_for(contract,configured())
 if getattr(item,'task_id',None):
  # A row holding an accepted task (a Kling image whose poll or download was interrupted) only resumes polling:
  # its one claim was spent on that task, so it runs with no claim and every POST is refused.
  require(not getattr(STATE,'active',None),'Nested paid execution denied')
  return run(item,**kwargs)
 claim_attempt(item,contract)
 require(not getattr(STATE,'active',None),'Nested paid execution denied')
 STATE.active={'id':item.id,'contract':contract,'quote':quote}
 try:return run(item,**kwargs)
 finally:STATE.active=None
def submit_upscale(run,item,**kwargs):
 # Magnific bypasses execute_admitted; claim the same one-shot attempt first.
 contract=execution_contract(item);quote=quote_for(contract,configured())
 claim_attempt(item,contract)
 require(not getattr(STATE,'active',None),'Nested paid execution denied')
 STATE.active={'id':item.id,'contract':contract,'quote':quote}
 try:return run(item,**kwargs)
 finally:STATE.active=None
def transcribe(run,claimed,*args,**kwargs):
 # Audio bypasses execute_admitted. Its claim follows the committed SUBMISSION_PENDING fence (never replayed), so a
 # refused claim here provably sent nothing and process_audio ends the row instead of holding it uncertain.
 from apps.integrations.transport import ProviderError
 try:
  require(not getattr(STATE,'active',None),'Nested paid execution denied')
  contract=execution_contract(claimed);quote=quote_for(contract,configured())
  claim_attempt(claimed,contract)
 except Exception as error:
  raise ProviderError('Paid Preview claim refused for this transcription; nothing was sent.',code='preview_paid_scope',may_have_submitted=False) from error
 STATE.active={'id':claimed.id,'contract':contract,'quote':quote}
 try:return run(claimed,*args,**kwargs)
 finally:STATE.active=None
def check_request(transport,method,url,body):
 """HttpTransport.request: anything but GET/HEAD must be a requested provider cancel or the active claim's one quoted POST,
 claimed ATTEMPTING->SUBMITTING, or a Nano Banana 3 busy retry that ``unbilled_answer`` permitted."""
 if not enabled():return
 from django.db import connection
 from apps.integrations.transport import ProviderError
 # BytePlus asset-library transports (GetAsset, list, create/delete asset) are
 # not generation and each enforces its own exact endpoint/payload allowlist.
 if getattr(transport,'paid_guard_exempt',False) is True:return
 if cancel_allowed(method.upper(),url,body):return
 if interaction_delete_allowed(method.upper(),url,body):return
 # Vision query is a read-only POST, with an exact action and body contract. Never exempt its submit transport.
 from apps.generation.providers import omnihuman
 if method.upper()=='POST' and vision_task(url,body,omnihuman.QUERY):return
 if method.upper() not in ('GET','HEAD'):
  active=getattr(STATE,'active',None)
  if not active or method.upper()!='POST' or url not in active['quote']['allowed_paid_endpoints']:
   raise ProviderError('Paid Preview endpoint is outside the reserved scope.',code='preview_paid_scope',may_have_submitted=False)
  require(isinstance(body,dict),'Quoted JSON payload required')
  if active['contract']['kind']=='audio' and not audio_payload_matches(body,active['contract']):
   raise ProviderError('Transcription payload is outside the reserved scope.',code='preview_paid_scope',may_have_submitted=False)
  if active['contract']['kind']=='text' and not text_payload_matches(body,active['contract']):
   raise ProviderError('Board AI payload is outside the reserved scope.',code='preview_paid_scope',may_have_submitted=False)
  if active['contract']['kind']=='image' and configured()['approved_scope']!=UNLIMITED_SCOPE:
   require(not body.get('tools'),'Paid grounding/tool calls not authorized')
   generation=body.setdefault('generationConfig',{});generation.setdefault('maxOutputTokens',32768);generation.setdefault('candidateCount',1)
  for key,values in active['quote'].get('provider_payload_allowed_values',{}).items():
   value=body
   for part in key.split('.'):
    value=value.get(part) if isinstance(value,dict) else value[int(part)] if isinstance(value,list) and part.isdecimal() and int(part)<len(value) else None
   require(value in values,'Provider payload outside quote')
  for path,maximum in active['quote'].get('provider_payload_numeric_maxima',{}).items():
   value=body
   for part in path.split('.'):value=value.get(part) if isinstance(value,dict) else None
   require(type(value) in (int,float) and 0<=value<=maximum,'Missing or excessive priced token/output bound')
  require(connection.get_autocommit(),'Paid submit claim must be durable')
  if active.pop('unbilled_retry',False):
   active['posted']=True;return
  with connection.cursor() as cursor:cursor.execute('SELECT goal4_preview_paid_budget.transition(%s,%s,%s,%s)',[active['id'],fingerprint(active['contract']),'ATTEMPTING','SUBMITTING'])
  active['posted']=True
def unbilled_answer(record):
 """gemini.post_retrying_busy (generateContent or an Interactions create): the active Nano Banana 3 POST was answered with an unbilled 429/503, which permits one more
 POST in the same claim. A billed, missing or unknown answer never reaches here, so the claim stays spent."""
 if not enabled():return True
 from apps.generation.model_registry import model_definition
 from apps.generation.providers import gemini
 active=getattr(STATE,'active',None)
 if (not active or not active.get('posted') or active['contract']['kind']!='image' or
     (model_definition(active['contract']['model']) or {}).get('providerModelId') not in gemini.BUSY_RETRY_MODELS or
     active.get('unbilled_retries',0)>=len(gemini.BUSY_RETRY_BACKOFF_MS) or
     not (isinstance(record,dict) and record.get('provider')=='gemini' and record.get('phase')=='create' and
          record.get('httpStatus') in gemini.UNPROCESSED_STATUSES and record.get('unbilled') is True)):
  return False
 active.update(posted=False,unbilled_retry=True,unbilled_retries=active.get('unbilled_retries',0)+1)
 return True
CANCEL_ENDPOINTS={'DELETE':('byteplus','https://ark.ap-southeast.bytepluses.com/api/v3/contents/generations/tasks/','')}
def vision_task(url,body,action):
 """The task id of an exact OmniHuman Vision request for ``action`` (a {req_key, task_id} body only), else None."""
 from apps.generation.providers import omnihuman
 if (url==omnihuman.endpoint(action) and isinstance(body,dict) and set(body)=={'req_key','task_id'}
     and body['req_key']==omnihuman.REQ_KEY and isinstance(body['task_id'],str) and re.fullmatch(r'[A-Za-z0-9_-]{1,128}',body['task_id'])):
  return body['task_id']
 return None
def cancel_allowed(method,url,body=None):
 """A provider cancel spends nothing: DELETE of the ModelArk task URL or POST of the Interactions /{id}/cancel URL
 (each without a body), or the OmniHuman CVCancelTask POST with its exact {req_key, task_id} body, only for the task
 of a queued or running Veevee generation of that provider whose cancellation has been requested."""
 from urllib.parse import quote,unquote
 from django.db.models import Q
 from apps.generation.models import Generation
 from apps.generation.providers import omnihuman
 from apps.generation.services.cancellation import ACTIVE,provider_for
 if body is not None:
  provider,task_id='omnihuman',method=='POST' and vision_task(url,body,omnihuman.CANCEL)
 else:
  from apps.generation.providers import omni
  provider,prefix,suffix=('omni',omni.build_endpoint()+'/', '/cancel') if method=='POST' and url.startswith('https://aiplatform.googleapis.com/v1beta1/projects/') else CANCEL_ENDPOINTS.get(method,(None,'',''))
  if not provider or not url.startswith(prefix) or not url.endswith(suffix):return False
  task_id=unquote(url[len(prefix):len(url)-len(suffix)])
  if prefix+quote(task_id,safe='')+suffix!=url:return False
 if not task_id:return False
 rows=Generation.objects.filter(status__in=ACTIVE,cancellation_state='requested').filter(Q(task_id=task_id)|Q(candidate_task_ids__contains=[task_id]))
 return any(provider_for(row)==provider or (provider=='omni' and provider_for(row)=='nb3') for row in rows)
def wrap_wsgi(application):
 def guarded(environ,start_response):
  STATE.api_error=None;captured={}
  def capture(status,headers,exc_info=None):captured.update(status=status,headers=headers,exc_info=exc_info);return lambda data:None
  result=application(environ,capture)
  if STATE.api_error:
   if hasattr(result,'close'):result.close()
   data=json.dumps({'error':STATE.api_error,'code':'PREVIEW_PAID_BUDGET_HOLD'}).encode();start_response('409 Conflict',[('Content-Type','application/json'),('Content-Length',str(len(data))),('Cache-Control','no-store')]);return [data]
  start_response(captured['status'],captured['headers'],captured.get('exc_info'));return result
 return guarded


def interaction_delete_allowed(method,url,body):
 """Exact stored NB3 receipts only. This operation cannot create paid work."""
 if method!='DELETE' or body is not None:return False
 from urllib.parse import quote
 from apps.generation.providers import omni,nb3_interactions
 from apps.generation.models import Generation
 prefix=omni.build_endpoint()+'/'
 if not url.startswith(prefix):return False
 from urllib.parse import unquote
 task_id=unquote(url[len(prefix):])
 if not task_id or prefix+quote(task_id,safe='')!=url:return False
 return any(nb3_interactions.uses_session(row) for row in Generation.objects.filter(task_id=task_id))
