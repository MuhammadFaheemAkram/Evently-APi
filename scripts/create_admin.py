"""
Create an ADMIN account, or make an existing attendee an admin.

    python -m scripts.create_admin --email you@example.com --name "Your Name"

The password is ASKED for (typed twice, not shown). It isn't a command-line
argument, which would end up in your shell history and in `ps` output for
every user on the machine. For automation, set ADMIN_PASSWORD in the
environment instead.

WHY A SCRIPT AND NOT AN ENDPOINT
Every API endpoint is reachable from the internet. An endpoint that creates
admins would need protecting by... an admin. So the first admin is created by
someone who can already run commands on the server: a "bootstrap" step,
like `createsuperuser` in Django.
"""

import argparse
import asyncio
import getpass
import os
import sys

from sqlalchemy import select

from app.core.database import SessionLocal, engine
from app.core.security import hash_password
from app.models import User, UserRole


def ask_password() -> str:
    from_environment = os.environ.get("ADMIN_PASSWORD")
    if from_environment:
        return from_environment
    first = getpass.getpass("Password (at least 8 characters): ")
    second = getpass.getpass("Repeat the password: ")
    if first != second:
        sys.exit("The passwords don't match.")
    if len(first) < 8:
        sys.exit("The password must be at least 8 characters.")
    return first


async def main(email: str, name: str) -> None:
    email = email.strip().lower()
    async with SessionLocal() as db:
        user = await db.scalar(select(User).where(User.email == email))
        if user is None:
            password = ask_password()
            user = User(
                email=email,
                full_name=name,
                hashed_password=await hash_password(password),
                role=UserRole.ADMIN,
            )
            db.add(user)
            print(f"Created admin {email}.")
        elif user.role == UserRole.ORGANIZER:
            sys.exit("This user is an organizer; use a separate account for admin work.")
        else:
            user.role = UserRole.ADMIN
            print(f"{email} is now an admin.")
        await db.commit()
    await engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Create or promote an Evently admin.")
    parser.add_argument("--email", required=True)
    parser.add_argument("--name", default="Admin")
    arguments = parser.parse_args()
    asyncio.run(main(arguments.email, arguments.name))
