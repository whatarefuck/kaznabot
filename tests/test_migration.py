"""Смена id чата (группа → супергруппа): Telegram присылает два служебных сообщения почти одновременно."""

import asyncio
from pathlib import Path
from typing import Any, cast

import pytest
from aiogram.types import User as TgUser
from sqlalchemy.ext.asyncio import AsyncSession

from kaznabot import repo
from kaznabot.db import Member, create_tables, make_engine, make_sessionmaker

OLD, NEW = -55, -1000000000055
NAMES = ["Байназар", "Арслан", "Искандар", "Равиль", "Данил", "Амир"]


async def seed(session: AsyncSession) -> list[int]:
    ids = []
    for tg_id, name in enumerate(NAMES, 1):
        user = await repo.upsert_user(session, TgUser(id=tg_id, is_bot=False, first_name=name))
        await repo.ensure_member(session, OLD, user, activate=True, display_name=name)
        ids.append(user.id)
    await session.commit()
    return ids


async def roster(session: AsyncSession, chat_id: int) -> dict[str, bool]:
    return {m.name: m.active for m in await repo.members(session, chat_id)}


async def test_second_migration_racing_the_first_keeps_everyone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Так и случилось в проде: второй перенос прочитал участников по старому id, первый в это время
    перенёс их и сохранил, и второй удалил всех как «дубли самих себя»."""
    engine = make_engine(f"sqlite+aiosqlite:///{tmp_path}/race.db")
    await create_tables(engine)
    sessions = make_sessionmaker(engine)
    async with sessions() as s:
        await seed(s)

    original = repo._member
    first_done = False

    async def member_after_first_migration(session: AsyncSession, chat_id: int, user_id: int) -> Member | None:
        nonlocal first_done
        if not first_done:  # первый перенос успевает целиком, пока второй уже прочитал старый список
            first_done = True
            async with sessions() as a:
                await repo.migrate_chat(a, OLD, NEW)
                await a.commit()
        return await original(session, chat_id, user_id)

    monkeypatch.setattr(repo, "_member", member_after_first_migration)
    async with sessions() as b:
        await repo.migrate_chat(b, OLD, NEW)
        await b.commit()
    monkeypatch.setattr(repo, "_member", original)

    async with sessions() as s:
        assert await roster(s, NEW) == dict.fromkeys(NAMES, True)
        assert await roster(s, OLD) == {}
    await engine.dispose()


async def test_concurrent_service_messages_are_serialized(tmp_path: Path) -> None:
    from kaznabot.handlers import chats

    engine = make_engine(f"sqlite+aiosqlite:///{tmp_path}/race.db")
    await create_tables(engine)
    sessions = make_sessionmaker(engine)
    async with sessions() as s:
        ids = await seed(s)
        await repo.create_expense(
            s, chat_id=OLD, payer_id=ids[0], created_by_id=ids[0], title="Хлеб", items=[("Хлеб", 1, 600, ids)]
        )
        # Автор служебного сообщения уже «замечен» в новом чате — запись о нём там уже есть
        await repo.ensure_member(s, NEW, await repo.upsert_user(s, TgUser(id=1, is_bot=False, first_name="x")))
        await s.commit()

    sent: list[str] = []

    class Bot:
        async def send_message(self, chat_id: int, text: str) -> None:
            sent.append(text)

    class Checkpointer:
        async def adelete_thread(self, thread_id: str) -> None: ...

    class Assistant:
        checkpointer = Checkpointer()

    async def move(old: int, new: int) -> None:
        async with sessions() as s:
            await chats.move_chat(old, new, cast(Any, Bot()), s, cast(Any, Assistant()))

    await asyncio.gather(move(OLD, NEW), move(OLD, NEW))
    assert len(sent) == 1  # о переносе сообщаем один раз

    async with sessions() as s:
        assert await roster(s, NEW) == dict.fromkeys(NAMES, True)
        assert len(await repo.expenses_since(s, NEW, None)) == 1
    await engine.dispose()
