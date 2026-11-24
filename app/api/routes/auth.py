"""
Authentication endpoints (under /api/v1), the same contract as SpendWise:

    POST  /auth/register   create an ATTENDEE account      -> 201 (409 email taken)
    POST  /auth/login      email + password (FORM data)    -> tokens (401 wrong)
    POST  /auth/refresh    refresh token -> new tokens     -> 200 (401 log in again)
    POST  /auth/logout     revoke this login's tokens      -> 204
    GET   /auth/me         who am I? (includes the role)
    PATCH /auth/me         name / avatar / time zone (the Profile screen)

TRY IT IN SWAGGER (/docs): register, then "Authorize" (top right) with your
email as "username".
"""

from typing import Annotated

from fastapi import APIRouter, Depends, Request, status
from fastapi.security import OAuth2PasswordRequestForm

from app.api.deps import AuthServiceDep, CurrentUser
from app.schemas import RefreshRequest, TokenResponse, UserRegister, UserResponse, UserUpdate

router = APIRouter(prefix="/auth", tags=["Auth"])


@router.post("/register", response_model=UserResponse, status_code=status.HTTP_201_CREATED)
async def register(user_in: UserRegister, service: AuthServiceDep):
    """
    Create an account. Every new account is an **ATTENDEE**; sending `role`
    is rejected (422). Organizers are created by an admin.
    """
    return await service.register(user_in)


@router.post("/login", response_model=TokenResponse)
async def login(form: Annotated[OAuth2PasswordRequestForm, Depends()], request: Request, service: AuthServiceDep):
    """
    Form data (OAuth2 standard): `username=<email>&password=<password>`.
    (Android/Retrofit: `@FormUrlEncoded` + `@Field("username")`.)

    **429** `RATE_LIMITED` + `Retry-After` after too many attempts (Phase 7):
    20 per minute per IP address, 5 per minute per email.
    """
    client_ip = request.client.host if request.client else "unknown"
    return await service.login(email=form.username, password=form.password, client_ip=client_ip)


@router.post("/refresh", response_model=TokenResponse)
async def refresh_tokens(body: RefreshRequest, service: AuthServiceDep):
    """
    New access token AND new refresh token; the old refresh token stops working.
    **401** unknown / expired / revoked / reused (reuse logs that device out) · **403** disabled.
    """
    return await service.refresh(body.refresh_token)


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
async def logout(body: RefreshRequest, service: AuthServiceDep):
    """Revoke this device's refresh tokens. Always 204."""
    await service.logout(body.refresh_token)


@router.get("/me", response_model=UserResponse)
async def read_current_user(user: CurrentUser):
    """The logged-in user, including `role` (the app shows organizer tools only for ORGANIZER)."""
    return user


@router.patch("/me", response_model=UserResponse)
async def update_current_user(user_in: UserUpdate, user: CurrentUser, service: AuthServiceDep):
    """Change `fullName`, `avatarUrl` (null removes it) and/or `timeZone`. Never the role."""
    return await service.update_profile(user, user_in)
