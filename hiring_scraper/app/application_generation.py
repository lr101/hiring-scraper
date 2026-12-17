from pathlib import Path
from typing import Literal

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field

from hiring_scraper.app import codex_runtime, laptop_gpu, remote_matching
from hiring_scraper.app.codex_usage import evaluate

router = APIRouter(prefix='/api/v1', tags=['application-preparation'])

ProviderId = Literal['codex', 'claude', 'antigravity']


class StrictModel(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)


@router.get('/application-preparation')
def preparation_status(provider: ProviderId | None = Query(default=None)):
    return JSONResponse(codex_runtime.status(provider=provider), headers={'Cache-Control': 'no-store'})


class ProviderSetting(StrictModel):
    provider: ProviderId


@router.put('/application-preparation/provider')
def set_preparation_provider(request: ProviderSetting):
    codex_runtime.set_provider(request.provider)
    return JSONResponse(codex_runtime.status(), headers={'Cache-Control': 'no-store'})


class ModelSetting(StrictModel):
    model: str | None = Field(default=None, min_length=1, max_length=100, pattern=r'^[A-Za-z0-9][A-Za-z0-9._-]*$')
    provider: ProviderId | None = None


@router.get('/application-preparation/usage')
def preparation_usage(provider: ProviderId | None = Query(default=None)):
    """Subscription usage windows for the settings overview; never starts a model turn."""
    state = codex_runtime.status(provider=provider)
    connected = bool(state.get('enabled'))
    provider_id = state.get('provider_id')
    usage = codex_runtime.subscription_usage(provider=provider_id) if connected else evaluate(None)
    return JSONResponse({
        'connected': connected,
        'provider': state.get('provider'),
        'provider_id': provider_id,
        'label': state.get('label'),
        'metered': state.get('metered', True),
        **usage,
    }, headers={'Cache-Control': 'no-store'})


@router.get('/matching-model')
def matching_model():
    """The matching model selected in Settings, and whether it can run now."""
    return JSONResponse(remote_matching.status(), headers={'Cache-Control': 'no-store'})


class MatchingModeSetting(StrictModel):
    mode: Literal['luna', 'claude', 'antigravity', 'local', 'static']


@router.put('/matching-model')
def set_matching_model(request: MatchingModeSetting):
    remote_matching.set_mode(request.mode)
    return JSONResponse(remote_matching.status(), headers={'Cache-Control': 'no-store'})


class LaptopGpuSetting(StrictModel):
    enabled: bool
    address: str = Field(default='', max_length=253)


@router.get('/matching-model/laptop-gpu')
def laptop_gpu_status():
    """Laptop GPU setting and a fresh check of both laptop model servers."""
    return JSONResponse(laptop_gpu.status(), headers={'Cache-Control': 'no-store'})


@router.put('/matching-model/laptop-gpu')
def set_laptop_gpu(request: LaptopGpuSetting):
    try:
        laptop_gpu.save(request.enabled, request.address)
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    return JSONResponse(laptop_gpu.status(), headers={'Cache-Control': 'no-store'})


SETUP_SCRIPT = Path(__file__).with_name('laptop_gpu_setup.sh')


@router.get('/matching-model/laptop-setup.sh')
def laptop_setup_script():
    """Setup script for the laptop, with the address from Settings filled in."""
    address = laptop_gpu.settings()['address']
    script = SETUP_SCRIPT.read_text().replace('__RADIUS_LAPTOP_ADDRESS__', address, 1)
    return Response(script, media_type='text/x-shellscript', headers={
        'Content-Disposition': 'attachment; filename="radius-laptop-gpu.sh"', 'Cache-Control': 'no-store'})


@router.put('/application-preparation/model')
def set_preparation_model(request: ModelSetting):
    codex_runtime.set_model(request.model, provider=request.provider)
    return JSONResponse(codex_runtime.status(provider=request.provider), headers={'Cache-Control': 'no-store'})


class ConnectionAction(StrictModel):
    provider: ProviderId | None = None


class LoginCodeAction(StrictModel):
    code: str = Field(min_length=1, max_length=2048)
    provider: ProviderId | None = None


@router.post('/application-preparation/login')
def preparation_login(request: ConnectionAction):
    return JSONResponse(codex_runtime.start_login(provider=request.provider), headers={'Cache-Control': 'no-store'})


@router.post('/application-preparation/login/code')
def preparation_login_code(request: LoginCodeAction):
    return JSONResponse(codex_runtime.submit_login_code(request.code, provider=request.provider),
                        headers={'Cache-Control': 'no-store'})


@router.post('/application-preparation/logout')
def preparation_logout(request: ConnectionAction):
    return JSONResponse(codex_runtime.logout(provider=request.provider), headers={'Cache-Control': 'no-store'})
