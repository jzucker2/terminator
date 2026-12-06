from fastapi import APIRouter

from app.api.deps import CurrentUser
from app.models import User
from app.models.user import UserPublic

router = APIRouter(prefix="/users", tags=["users"])


@router.get("/me", response_model=UserPublic)
async def read_me(user: CurrentUser) -> User:
    return user
