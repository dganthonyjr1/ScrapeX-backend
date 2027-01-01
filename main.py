"""
ScrapeX Backend API
FastAPI application for healthcare facility scraping, analysis, and autonomous calling
"""

from fastapi import FastAPI, HTTPException, BackgroundTasks
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel
from typing import List, Optional, Dict
from datetime import datetime
import json
import logging
import os
import requests

from universal_scraper import UniversalBusinessScraper
from finder import BusinessFinder
from verify import verify_record
from push import client_from_env, pipeline_configured, push_records, PushNotConnected, PushError
from club import basilio_client_from_env, basilio_configured, join_club, ClubNotConnected
from directory_scraper import DirectoryScraper
from integrated_scraper import IntegratedScrapingPipeline
from batch_processor import BatchProcessor
from supabase_manager import db_manager
from resource_manager import resource_manager
from ai_analysis_engine import HealthcareAIAnalyzer
# Removed: from autonomous_caller import AutonomousCallManager - Using Retell AI directly
from human_ai_caller import HumanAICaller
from multilingual_caller import MultilingualAICaller
from retell_webhook_handler import webhook_handler

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Initialize FastAPI app
app = FastAPI(
    title="ScrapeX Universal Business API",
    description="API for scraping, analyzing, and calling ANY business type",
    version="1.0.0"
)

# Add CORS middleware
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Initialize services
# Version: 2.0 - Automated Calling with Universal Scraper
scraper = UniversalBusinessScraper()
finder = BusinessFinder(scraper=scraper)
directory_scraper = DirectoryScraper()
integrated_pipeline = IntegratedScrapingPipeline(max_workers=5)
batch_processor = BatchProcessor(batch_size=50, max_workers=5)
analyzer = HealthcareAIAnalyzer()
# Removed: call_manager = AutonomousCallManager() - Using Retell AI directly
human_caller = HumanAICaller()
multilingual_caller = MultilingualAICaller()

# Request/Response models
class ScrapeRequest(BaseModel):
    """Request to scrape any business"""
    url: str
    business_name: Optional[str] = None
    business_type: Optional[str] = None
    verify: bool = False

class BulkScrapeRequest(BaseModel):
    """Request to scrape multiple businesses"""
    urls: List[str]
    business_type: Optional[str] = None
    verify: bool = False

class FindRequest(BaseModel):
    """Request to find businesses by trade and town"""
    trade: str
    place: str
    limit: Optional[int] = 25
    verify: bool = False

class VerifyRequest(BaseModel):
    """Request to verify the contact details on a record.

    Give either a record (a dict in the shape the scrape and find
    doors return) or a job_id for a finished job in this service,
    whose records get verified and carry the blocks from then on.
    """
    record: Optional[Dict] = None
    job_id: Optional[str] = None

class PushRequest(BaseModel):
    """Request to push finished records into the pipeline in HighLevel.

    Give either a job_id for a finished job in this service (every
    record it holds gets pushed) or a list of records in the shape
    the scrape, find, and directory doors return. `source` ("find",
    "scrape", or "directory") overrides where the records say they
    came from, for the source tag.
    """
    job_id: Optional[str] = None
    records: Optional[List[Dict]] = None
    source: Optional[str] = None

class ClubSignupRequest(BaseModel):
    """One loyalty club signup, exactly as Rosa's site form sends it.

    Every field is optional here on purpose: the form can send any
    of them blank, and the door answers with a plain 400 reason
    (a name and a phone are what a member needs) instead of a
    framework error the site cannot show anyone.
    """
    name: Optional[str] = None
    lastname: Optional[str] = None
    phone: Optional[str] = None
    email: Optional[str] = None
    memberCode: Optional[str] = None
    lang: Optional[str] = None

class DirectoryScrapeRequest(BaseModel):
    """Request to scrape a business directory"""
    directory_url: str
    max_businesses: Optional[int] = None
    max_pages: int = 10
    use_batch_processing: bool = True
    batch_size: int = 50

class AnalysisRequest(BaseModel):
    """Request to analyze scraped business data"""
    business_data: Dict

class CallRequest(BaseModel):
    """Request to trigger an autonomous call"""
    facility_name: str
    phone_number: str
    analysis_data: Dict

class JobResponse(BaseModel):
    """Response for a job"""
    job_id: str
    status: str
    created_at: str
    data: Optional[Dict] = None


# In-memory job storage (in production, use database)
jobs_db = {}
job_counter = 0


def generate_job_id() -> str:
    """Generate unique job ID"""
    global job_counter
    job_counter += 1
    return f"job_{job_counter:06d}"


def _attach_verification(record: Dict) -> Dict:
    """
    Attach the free verification block to one business record.
    Verification must never break a proven door: if the checks
    themselves fail, the record carries that plainly instead of
    taking the job down with it.
    """
    if not isinstance(record, dict):
        return record
    try:
        record['verification'] = verify_record(record)
    except Exception as e:
        logger.error(f"Verification failed for one record: {str(e)}")
        record['verification'] = {
            'method': 'free local checks',
            'status': 'error',
            'error': f'verification itself failed: {str(e)}',
        }
    return record


@app.get("/")
async def root():
    """Root endpoint"""
    return {
        "name": "ScrapeX Universal Business API",
        "version": "1.0.0",
        "status": "running",
        "endpoints": {
            "scrape": "/api/v1/scrape",
            "scrape_directory": "/api/v1/scrape-directory",
            "bulk_scrape": "/api/v1/bulk-scrape",
            "find": "/api/v1/find",
            "verify": "/api/v1/verify",
            "push": "/api/v1/push",
            "club_signup": "/api/v1/club-signup",
            "analyze": "/api/v1/analyze",
            "call": "/api/v1/call",
            "jobs": "/api/v1/jobs",
            "calls": "/api/v1/calls",
            "health": "/health",
            "note": "For large directories (100+ businesses), set use_batch_processing=true"
        }
    }


@app.get("/health")
async def health_check():
    """Health check endpoint"""
    return {
        "status": "healthy",
        "timestamp": datetime.now().isoformat(),
        "services": {
            "scraper": "ready",
            "analyzer": "ready",
            "call_manager": "ready",
            "pipeline": "ready" if pipeline_configured() else "not connected",
            "club_signup": "ready" if basilio_configured() else "not connected"
        }
    }


@app.get("/debug")
async def debug_info():
    """Debug endpoint to show what's actually loaded"""
    return {
        "scraper_class": scraper.__class__.__name__,
        "scraper_module": scraper.__class__.__module__,
        "scraper_file": scraper.__class__.__module__.__file__ if hasattr(scraper.__class__.__module__, '__file__') else "unknown",
        "scraper_methods": [m for m in dir(scraper) if not m.startswith('_')],
        "git_commit": "c6bd3f231b0da6681afa019b07b477a89dc9f5c7",
        "timestamp": datetime.now().isoformat()
    }


@app.post("/api/v1/scrape")
async def scrape_business(request: ScrapeRequest, background_tasks: BackgroundTasks):
    """
    Scrape a single business website (any type)
    
    Args:
        request: ScrapeRequest with URL and optional business type
        
    Returns:
        Job ID for tracking
    """
    try:
        job_id = generate_job_id()
        
        # Create job record
        jobs_db[job_id] = {
            'id': job_id,
            'type': 'scrape',
            'status': 'processing',
            'created_at': datetime.now().isoformat(),
            'url': request.url,
            'business_name': request.business_name,
            'business_type': request.business_type,
            'result': None,
            'error': None
        }
        
        # Process in background
        background_tasks.add_task(
            _process_scrape_job,
            job_id,
            request.url,
            request.business_type,
            request.verify
        )
        
        return {
            'job_id': job_id,
            'status': 'processing',
            'message': 'Scraping job started'
        }
        
    except Exception as e:
        logger.error(f"Failed to start scrape job: {str(e)}")
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/v1/bulk-scrape")
async def bulk_scrape(request: BulkScrapeRequest, background_tasks: BackgroundTasks):
    """
    Scrape multiple businesses (any type)
    
    Args:
        request: BulkScrapeRequest with list of URLs
        
    Returns:
        Job ID for tracking
    """
    try:
        job_id = generate_job_id()
        
        # Create job record
        jobs_db[job_id] = {
            'id': job_id,
            'type': 'bulk_scrape',
            'status': 'processing',
            'created_at': datetime.now().isoformat(),
            'urls': request.urls,
            'total_urls': len(request.urls),
            'processed': 0,
            'results': [],
            'error': None
        }
        
        # Process in background
        background_tasks.add_task(
            _process_bulk_scrape_job,
            job_id,
            request.urls,
            request.business_type,
            request.verify
        )
        
        return {
            'job_id': job_id,
            'status': 'processing',
            'message': f'Bulk scraping job started for {len(request.urls)} URLs'
        }
        
    except Exception as e:
        logger.error(f"Failed to start bulk scrape job: {str(e)}")
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/v1/find")
async def find_businesses(request: FindRequest, background_tasks: BackgroundTasks):
    """
    Find businesses by trade and town on the map (OpenStreetMap).
    No list of addresses needed: the finder discovers them, and the
    ones with a website are run through the site scraper.

    Args:
        request: FindRequest with trade, place, and an optional limit
            (default 25, hard cap 100)

    Returns:
        Job ID for tracking
    """
    try:
        job_id = generate_job_id()

        # Create job record
        jobs_db[job_id] = {
            'id': job_id,
            'type': 'find',
            'status': 'processing',
            'created_at': datetime.now().isoformat(),
            'trade': request.trade,
            'place': request.place,
            'limit': request.limit,
            'total_found': 0,
            'processed': 0,
            'results': [],
            'result': None,
            'error': None
        }

        # Process in background
        background_tasks.add_task(
            _process_find_job,
            job_id,
            request.trade,
            request.place,
            request.limit,
            request.verify
        )

        return {
            'job_id': job_id,
            'status': 'processing',
            'message': f'Find job started for {request.trade} in {request.place}'
        }

    except Exception as e:
        logger.error(f"Failed to start find job: {str(e)}")
        raise HTTPException(status_code=500, detail=str(e))


def _job_records(job: Dict) -> List[Dict]:
    """Every business record a finished job holds, wherever its
    shape keeps them: a single scrape keeps one record in result,
    bulk keeps a list in results, find and directory keep their
    businesses inside result (and find mirrors them in results)."""
    records: List[Dict] = []
    seen = set()

    def add(candidate):
        if isinstance(candidate, dict) and id(candidate) not in seen:
            seen.add(id(candidate))
            records.append(candidate)

    result = job.get('result')
    if isinstance(result, dict):
        businesses = result.get('businesses')
        if isinstance(businesses, list) and businesses:
            for business in businesses:
                add(business)
        elif any(k in result for k in ('phone', 'email', 'business_name', 'name')):
            add(result)
    results = job.get('results')
    if isinstance(results, list):
        for item in results:
            add(item)
    return records


@app.post("/api/v1/verify")
async def verify_details(request: VerifyRequest):
    """
    Grade the contact details on a business record with free, local
    checks: email address shape, whether the domain takes mail,
    throwaway domains, role boxes, and phone number patterns against
    the numbering plans. No mailbox is probed and no number is rung.

    Give a record, and the same record comes back with a
    "verification" block on it. Give a job_id for a finished job,
    and every record that job holds gets its block, written onto
    the job itself so GET /api/v1/jobs/{job_id} shows them too.
    """
    if request.record is not None:
        record = dict(request.record)
        _attach_verification(record)
        return record

    if request.job_id:
        job = jobs_db.get(request.job_id)
        if not job:
            raise HTTPException(status_code=404, detail=f"Job {request.job_id} not found")
        if job.get('status') == 'processing':
            raise HTTPException(
                status_code=409,
                detail="That job is still processing; verify it once it finishes"
            )
        records = _job_records(job)
        for record in records:
            _attach_verification(record)
        return {
            'job_id': request.job_id,
            'type': job.get('type'),
            'job_status': job.get('status'),
            'verified_count': len(records),
            'records': records,
        }

    raise HTTPException(status_code=400, detail="Give a record or a job_id")


@app.post("/api/v1/push")
async def push_to_pipeline(request: PushRequest):
    """
    Land finished records in the pipeline in HighLevel as contacts,
    tagged with where they came from and how they graded. Contacts
    and tags only: this door never sends a message, never enrolls
    anyone in a workflow, and never touches an opportunity.

    Give a job_id for a finished job, and every record it holds is
    pushed; or give the records themselves. Each record is deduped
    before it is created (email first, then phone, then name plus
    address), so pushing the same job twice updates instead of
    duplicating. A record with no phone and no email is skipped,
    with the reason "no way to reach them". The answer reports each
    record as pushed, updated, skipped, or failed, with the reason
    and the contact id when there is one.

    The connection rides on the GHL_API_TOKEN environment variable
    (and GHL_LOCATION_ID, defaulting to the SIA Partner location).
    With no token set, the door answers "not connected" and nothing
    is attempted.
    """
    try:
        client = client_from_env()
    except PushNotConnected as e:
        return {
            'status': 'not_connected',
            'connected': False,
            'message': str(e),
            'hint': (
                'Set GHL_API_TOKEN on the service (and GHL_LOCATION_ID '
                'to change the target location), then try again.'
            ),
        }

    job_type = None
    if request.job_id:
        job = jobs_db.get(request.job_id)
        if not job:
            raise HTTPException(status_code=404, detail=f"Job {request.job_id} not found")
        if job.get('status') == 'processing':
            raise HTTPException(
                status_code=409,
                detail="That job is still processing; push it once it finishes"
            )
        records = _job_records(job)
        job_type = job.get('type')
    elif request.records is not None:
        records = request.records
    else:
        raise HTTPException(status_code=400, detail="Give a job_id or a list of records")

    outcome = push_records(records, client, source=request.source, job_type=job_type)
    return {
        'status': 'completed',
        'connected': True,
        'job_id': request.job_id,
        **outcome,
    }


@app.post("/api/v1/club-signup")
async def club_signup(request: ClubSignupRequest):
    """
    Join Rosa's loyalty club. Her site form posts one signup here
    (name, lastname, phone, email, memberCode, lang), and the member
    is upserted into Barbería Basilio's own HighLevel location as a
    contact carrying the club-de-lealtad tag. This door is the free
    replacement for the premium inbound webhook workflow: our own
    pipe, the HighLevel API, no premium trigger anywhere.

    The search runs before any create, by phone and then by email,
    so joining twice updates the member instead of duplicating them.
    The member code is not stored in HighLevel (there is no field
    for it); it comes back in the answer so the site can show the
    member their code. Contacts and tags only: no message is sent
    and nobody is enrolled in anything.

    The connection rides on the GHL_BASILIO_TOKEN environment
    variable, a token for Rosa's location only. With no token set,
    the door answers "not connected" and nothing is attempted. A
    signup with no name or no usable phone gets a 400 with the
    reason. Cross origin calls from barberiabasilio.com ride the
    app's CORS middleware, which already covers every door.
    """
    try:
        client = basilio_client_from_env()
    except ClubNotConnected as e:
        return {
            'status': 'not_connected',
            'connected': False,
            'message': str(e),
            'hint': (
                'Set GHL_BASILIO_TOKEN on the service (a Private '
                'Integration in the Barbería Basilio location, contacts '
                'view and edit scopes), then try again.'
            ),
        }

    try:
        outcome = join_club(request.dict(), client)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except PushError as e:
        return JSONResponse(
            status_code=502,
            content={'status': 'failed', 'reason': str(e)},
        )

    return {
        'status': 'joined',
        'contact_id': outcome['contact_id'],
        'memberCode': outcome['member_code'],
    }


@app.post("/api/v1/scrape-directory")
async def scrape_directory(request: DirectoryScrapeRequest, background_tasks: BackgroundTasks):
    """
    Scrape a business directory (Chamber of Commerce, tourism sites, etc.)
    
    SAFETY FEATURES:
    - Rate limiting: Max 5 concurrent jobs per user
    - Batch size capped at 50 businesses
    - Job timeout: 30 minutes
    - Results stored in database
    
    Args:
        request: DirectoryScrapeRequest with directory URL
        
    Returns:
        Job ID for tracking
    """
    try:
        # TODO: Get user_id from auth token
        user_id = "demo_user"  # Replace with actual auth
        
        # Check rate limits
        limit_check = resource_manager.check_can_start_job(user_id)
        if not limit_check['can_start']:
            raise HTTPException(status_code=429, detail=limit_check['message'])
        
        # Validate and cap batch size
        batch_size = resource_manager.validate_batch_size(request.batch_size)
        
        # Generate job ID
        job_id = generate_job_id()
        
        # Register job with resource manager
        resource_manager.register_job(job_id, user_id)
        
        # Create job in database
        db_manager.create_job(
            job_id=job_id,
            user_id=user_id,
            job_type='directory_scrape',
            directory_url=request.directory_url,
            max_businesses=request.max_businesses,
            max_pages=request.max_pages,
            batch_size=batch_size
        )
        
        # Also store in memory for backward compatibility
        jobs_db[job_id] = {
            'id': job_id,
            'type': 'directory_scrape',
            'status': 'processing',
            'created_at': datetime.now().isoformat(),
            'directory_url': request.directory_url,
            'max_businesses': request.max_businesses,
            'max_pages': request.max_pages,
            'batch_size': batch_size,
            'result': None,
            'error': None
        }
        
        # Process in background
        background_tasks.add_task(
            _process_directory_scrape_job_safe,
            job_id,
            user_id,
            request.directory_url,
            request.max_businesses,
            request.max_pages,
            batch_size,
            request.use_batch_processing
        )
        
        return {
            'job_id': job_id,
            'status': 'processing',
            'message': f'Directory scraping job started for {request.directory_url}',
            'batch_size': batch_size,
            'estimated_time_minutes': (request.max_businesses or 50) / 5 if request.max_businesses else 10
        }
        
    except Exception as e:
        logger.error(f"Failed to start directory scrape job: {str(e)}")
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/v1/analyze")
async def analyze_business(request: AnalysisRequest, background_tasks: BackgroundTasks):
    """
    Analyze scraped business data for opportunities
    
    Args:
        request: AnalysisRequest with facility data
        
    Returns:
        Job ID for tracking
    """
    try:
        job_id = generate_job_id()
        
        # Create job record
        jobs_db[job_id] = {
            'id': job_id,
            'type': 'analysis',
            'status': 'processing',
            'created_at': datetime.now().isoformat(),
            'business_name': request.business_data.get('business_name'),
            'result': None,
            'error': None
        }
        
        # Process in background
        background_tasks.add_task(
            _process_analysis_job,
            job_id,
            request.business_data
        )
        
        return {
            'job_id': job_id,
            'status': 'processing',
            'message': 'Analysis job started'
        }
        
    except Exception as e:
        logger.error(f"Failed to start analysis job: {str(e)}")
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/v1/call")
async def trigger_call(request: CallRequest, background_tasks: BackgroundTasks):
    """
    Trigger an autonomous call to a healthcare facility
    
    Args:
        request: CallRequest with facility and phone info
        
    Returns:
        Call initiation response
    """
    try:
        # Trigger call via Retell AI
        result = await _initiate_retell_call(
            business_name=request.facility_name,
            phone_number=request.phone_number
        )
        
        return result
        
    except Exception as e:
        logger.error(f"Failed to trigger call: {str(e)}")
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/v1/jobs/{job_id}")
async def get_job(job_id: str):
    """
    Get job status and results
    
    Args:
        job_id: Job ID to retrieve
        
    Returns:
        Job status and results
    """
    if job_id not in jobs_db:
        raise HTTPException(status_code=404, detail="Job not found")
    
    return jobs_db[job_id]


@app.get("/api/v1/jobs")
async def list_jobs(limit: int = 50):
    """
    List all jobs
    
    Args:
        limit: Maximum number of jobs to return
        
    Returns:
        List of jobs
    """
    jobs = list(jobs_db.values())
    return {
        'total': len(jobs),
        'jobs': jobs[-limit:]
    }


@app.get("/api/v1/calls")
async def get_calls(facility_name: Optional[str] = None):
    """
    Get call history
    
    Args:
        facility_name: Optional filter by facility name
        
    Returns:
        Call history
    """
    calls = call_manager.get_call_history(facility_name)
    stats = call_manager.get_call_statistics()
    
    return {
        'total_calls': len(calls),
        'statistics': stats,
        'calls': calls
    }


@app.get("/api/v1/calls/statistics")
async def get_call_statistics():
    """
    Get call statistics
    
    Returns:
        Call statistics and metrics
    """
    stats = call_manager.get_call_statistics()
    return stats


# Phone number formatting function
def format_phone_to_e164(phone: str) -> str:
    """Convert phone number to E.164 format (+1XXXXXXXXXX)"""
    import re
    # Remove all non-digit characters
    digits = re.sub(r'\D', '', phone)
    
    # If it starts with 1 and has 11 digits, add +
    if len(digits) == 11 and digits.startswith('1'):
        return f'+{digits}'
    # If it has 10 digits, add +1
    elif len(digits) == 10:
        return f'+1{digits}'
    # If it already starts with + return as is
    elif phone.startswith('+'):
        return phone
    else:
        # Return as is and let Retell reject if invalid
        return phone


# Retell AI call function
async def _initiate_retell_call(business_name: str, phone_number: str) -> Dict:
    """Initiate a call via Retell AI"""
    retell_api_key = os.getenv('RETELL_API_KEY')
    agent_id = os.getenv('RETELL_AGENT_ID', 'agent_05e8f725879b2997086400e39f')
    from_number = os.getenv('RETELL_FROM_NUMBER', '+16099084403')
    
    headers = {
        'Authorization': f'Bearer {retell_api_key}',
        'Content-Type': 'application/json'
    }
    
    # Format phone number to E.164
    formatted_phone = format_phone_to_e164(phone_number)
    
    call_config = {
        'agent_id': agent_id,
        'from_number': from_number,
        'to_number': formatted_phone,
        'metadata': {
            'business_name': business_name,
            'source': 'automated_scrape',
            'timestamp': datetime.now().isoformat()
        }
    }
    
    response = requests.post(
        'https://api.retellai.com/v2/create-phone-call',
        headers=headers,
        json=call_config
    )
    
    if response.status_code == 201:
        return response.json()
    else:
        raise Exception(f"Retell API error: {response.status_code} - {response.text}")


# Background task functions
async def _process_scrape_job(job_id: str, url: str, business_type: Optional[str] = None, verify: bool = False):
    """Process scrape job in background with automated calling"""
    try:
        # Scrape the business
        result = scraper.scrape_business(url, business_type)
        if verify:
            _attach_verification(result)
        jobs_db[job_id]['status'] = 'completed'
        jobs_db[job_id]['result'] = result
        logger.info(f"Scrape job {job_id} completed")
        
        # Automatically initiate call if phone numbers found
        # Try both possible formats
        phone_numbers = result.get('contact_info', {}).get('phone_numbers', []) or result.get('phone', [])
        if phone_numbers:
            first_phone = phone_numbers[0]
            business_name = result.get('business_name', 'Unknown Business')
            
            # Check if automatic calling is enabled
            enable_auto_calling = os.getenv('ENABLE_AUTO_CALLING', 'false').lower() == 'true'
            
            if enable_auto_calling:
                logger.info(f"Initiating automated call to {first_phone} for {business_name}")
                
                # Initiate call via Retell AI
                try:
                    call_result = await _initiate_retell_call(business_name, first_phone)
                    jobs_db[job_id]['call_initiated'] = True
                    jobs_db[job_id]['call_id'] = call_result.get('call_id')
                    jobs_db[job_id]['call_phone'] = first_phone
                    logger.info(f"Call initiated successfully: {call_result.get('call_id')}")
                except Exception as call_error:
                    logger.error(f"Failed to initiate call: {str(call_error)}")
                    jobs_db[job_id]['call_initiated'] = False
                    jobs_db[job_id]['call_error'] = str(call_error)
            else:
                logger.info(f"Auto-calling disabled. Phone number found: {first_phone}")
                jobs_db[job_id]['call_initiated'] = False
                jobs_db[job_id]['call_phone'] = first_phone
                jobs_db[job_id]['call_error'] = 'Auto-calling disabled via ENABLE_AUTO_CALLING=false'
        else:
            logger.warning(f"No phone numbers found for {url}, skipping automated call")
            jobs_db[job_id]['call_initiated'] = False
            jobs_db[job_id]['call_error'] = 'No phone numbers found'
            
    except Exception as e:
        jobs_db[job_id]['status'] = 'failed'
        jobs_db[job_id]['error'] = str(e)
        logger.error(f"Scrape job {job_id} failed: {str(e)}")


async def _process_bulk_scrape_job(job_id: str, urls: List[str], business_type: Optional[str] = None, verify: bool = False):
    """Process bulk scrape job in background"""
    try:
        results = [scraper.scrape_business(u, business_type) for u in urls]
        if verify:
            for record in results:
                _attach_verification(record)
        jobs_db[job_id]['status'] = 'completed'
        jobs_db[job_id]['results'] = results
        jobs_db[job_id]['processed'] = len(results)
        logger.info(f"Bulk scrape job {job_id} completed")
    except Exception as e:
        jobs_db[job_id]['status'] = 'failed'
        jobs_db[job_id]['error'] = str(e)
        logger.error(f"Bulk scrape job {job_id} failed: {str(e)}")


async def _process_find_job(job_id: str, trade: str, place: str, limit: Optional[int] = 25, verify: bool = False):
    """Process find job in background"""
    try:
        result = finder.find_businesses(trade, place, limit=limit)
        if verify and isinstance(result, dict):
            for business in result.get('businesses', []):
                _attach_verification(business)
        if result.get('status') == 'failed':
            jobs_db[job_id]['status'] = 'failed'
            jobs_db[job_id]['error'] = result.get('error')
        else:
            jobs_db[job_id]['status'] = 'completed'
            jobs_db[job_id]['result'] = result
            jobs_db[job_id]['results'] = result.get('businesses', [])
            jobs_db[job_id]['total_found'] = result.get('total_found', 0)
            jobs_db[job_id]['processed'] = result.get('returned', 0)
        logger.info(f"Find job {job_id} finished")
    except Exception as e:
        jobs_db[job_id]['status'] = 'failed'
        jobs_db[job_id]['error'] = str(e)
        logger.error(f"Find job {job_id} failed: {str(e)}")


async def _process_directory_scrape_job(job_id: str, directory_url: str, 
                                        max_businesses: Optional[int] = None,
                                        max_pages: int = 10):
    """Process directory scrape job in background (legacy)"""
    try:
        result = integrated_pipeline.scrape_directory_and_businesses(
            directory_url,
            max_businesses=max_businesses,
            max_pages=max_pages
        )
        jobs_db[job_id]['status'] = 'completed'
        jobs_db[job_id]['result'] = result
        logger.info(f"Directory scrape job {job_id} completed - found {result.get('businesses_scraped', 0)} businesses")
    except Exception as e:
        jobs_db[job_id]['status'] = 'failed'
        jobs_db[job_id]['error'] = str(e)
        logger.error(f"Directory scrape job {job_id} failed: {str(e)}")


async def _process_directory_scrape_job_safe(job_id: str, user_id: str, directory_url: str,
                                            max_businesses: Optional[int] = None,
                                            max_pages: int = 10,
                                            batch_size: int = 50,
                                            use_batch_processing: bool = True):
    """Process directory scrape job with safety measures"""
    import time
    start_time = time.time()
    
    try:
        # Update job status
        db_manager.update_job(job_id, {'status': 'processing', 'started_at': datetime.now().isoformat()})
        jobs_db[job_id]['status'] = 'processing'
        
        # Check for timeout periodically
        if resource_manager.check_job_timeout(job_id):
            raise TimeoutError("Job exceeded 30 minute timeout")
        
        # Use batch processing for safety
        if use_batch_processing:
            logger.info(f"Using batch processing (batch_size={batch_size})")
            result = batch_processor.process_directory_in_batches(
                directory_url=directory_url,
                output_file=f"/tmp/job_{job_id}_results.json",
                max_businesses=max_businesses,
                max_pages=max_pages
            )
        else:
            logger.info("Using integrated pipeline")
            result = integrated_pipeline.scrape_directory_and_businesses(
                directory_url,
                max_businesses=max_businesses,
                max_pages=max_pages
            )
        
        # Save businesses to database
        if result.get('status') == 'success' or result.get('status') == 'completed':
            businesses = result.get('businesses', [])
            for business in businesses:
                db_manager.save_business(job_id, user_id, business)
        
        # Calculate stats
        duration = time.time() - start_time
        job_stats = resource_manager.get_job_stats(job_id)
        
        # Update job as completed
        db_manager.update_job(job_id, {
            'status': 'completed',
            'completed_at': datetime.now().isoformat(),
            'result': result,
            'processed_count': result.get('total_processed', 0),
            'successful_count': result.get('successful', 0),
            'failed_count': result.get('failed', 0),
            'duration_seconds': duration,
            'memory_used_mb': job_stats.get('memory_used_mb') if job_stats else None
        })
        
        jobs_db[job_id]['status'] = 'completed'
        jobs_db[job_id]['result'] = result
        
        logger.info(f"Directory scrape job {job_id} completed - {result.get('successful', 0)} businesses scraped in {duration:.1f}s")
        
    except TimeoutError as e:
        logger.error(f"Job {job_id} timed out: {str(e)}")
        db_manager.update_job(job_id, {'status': 'failed', 'error_message': str(e)})
        jobs_db[job_id]['status'] = 'failed'
        jobs_db[job_id]['error'] = str(e)
        
    except Exception as e:
        logger.error(f"Directory scrape job {job_id} failed: {str(e)}")
        db_manager.update_job(job_id, {'status': 'failed', 'error_message': str(e)})
        jobs_db[job_id]['status'] = 'failed'
        jobs_db[job_id]['error'] = str(e)
        
    finally:
        # Always unregister job to free up resources
        resource_manager.unregister_job(job_id)


async def _process_analysis_job(job_id: str, business_data: Dict):
    """Process analysis job in background"""
    try:
        result = analyzer.analyze_facility(business_data)
        jobs_db[job_id]['status'] = 'completed'
        jobs_db[job_id]['result'] = result
        logger.info(f"Analysis job {job_id} completed")
    except Exception as e:
        jobs_db[job_id]['status'] = 'failed'
        jobs_db[job_id]['error'] = str(e)
        logger.error(f"Analysis job {job_id} failed: {str(e)}")


@app.post("/api/v1/retell/webhook")
async def retell_webhook(request: dict):
    """
    Retell AI webhook endpoint for handling function calls and events
    
    This endpoint receives:
    - Function calls from the AI agent (e.g., send_payment_link)
    - Call lifecycle events (started, ended)
    
    Args:
        request: Webhook payload from Retell AI
        
    Returns:
        Response data for Retell AI
    """
    try:
        event_type = request.get("event")
        
        logger.info(f"Retell webhook received: {event_type}")
        
        if event_type == "function_call":
            # Handle function calls from the agent
            function_name = request.get("function_name")
            parameters = request.get("parameters", {})
            call_data = request.get("call", {})
            
            logger.info(f"Function call: {function_name} with params: {parameters}")
            
            result = webhook_handler.handle_function_call(
                function_name=function_name,
                parameters=parameters,
                call_data=call_data
            )
            
            return {
                "response": result.get("message", "Function executed"),
                "success": result.get("success", True)
            }
            
        elif event_type == "call_started":
            result = webhook_handler.handle_call_started(request.get("call", {}))
            return result
            
        elif event_type == "call_ended":
            result = webhook_handler.handle_call_ended(request.get("call", {}))
            return result
            
        else:
            logger.warning(f"Unknown webhook event: {event_type}")
            return {"status": "unknown_event"}
            
    except Exception as e:
        logger.error(f"Webhook error: {str(e)}")
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/chamber-partnership")
async def chamber_partnership():
    """Serve the Chamber & Tourism partnership page"""
    import os
    file_path = os.path.join(os.path.dirname(__file__), "static", "chamber-partnership.html")
    return FileResponse(file_path)

# Mount static files after all routes
try:
    app.mount("/static", StaticFiles(directory="static"), name="static")
except:
    pass  # Static files may not exist in all environments


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)


@app.post("/api/v1/import-urls")
async def import_urls(google_sheets_url: Optional[str] = None):
    """
    Import URLs from Google Sheets
    
    Args:
        google_sheets_url: Google Sheets share URL
        
    Returns:
        List of extracted URLs
    """
    try:
        import re
        
        if not google_sheets_url:
            raise HTTPException(status_code=400, detail="Google Sheets URL required")
        
        # Extract sheet ID
        match = re.search(r'/d/([a-zA-Z0-9-_]+)', google_sheets_url)
        if not match:
            raise HTTPException(status_code=400, detail="Invalid Google Sheets URL")
        
        sheet_id = match.group(1)
        csv_url = f'https://docs.google.com/spreadsheets/d/{sheet_id}/export?format=csv'
        
        # Fetch CSV
        response = requests.get(csv_url, timeout=10)
        response.raise_for_status()
        
        # Extract URLs
        urls = []
        for line in response.text.split('\n'):
            # Find all URLs in the line
            found_urls = re.findall(r'https?://[^\s,;"\'<>]+', line)
            urls.extend(found_urls)
        
        # Remove duplicates and clean
        urls = list(set([url.strip() for url in urls if url.strip()]))
        
        logger.info(f"Imported {len(urls)} URLs from Google Sheets")
        
        return {
            'success': True,
            'urls': urls,
            'count': len(urls),
            'message': f'Successfully imported {len(urls)} URLs'
        }
    
    except requests.exceptions.HTTPError as e:
        if e.response.status_code == 404:
            raise HTTPException(
                status_code=400,
                detail="Google Sheet not found or not publicly accessible. Make sure it's set to 'Anyone with the link can view'"
            )
        raise HTTPException(status_code=400, detail=f"Failed to fetch Google Sheet: {str(e)}")
    
    except Exception as e:
        logger.error(f"Failed to import URLs: {str(e)}")
        raise HTTPException(status_code=500, detail=str(e))
