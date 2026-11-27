"""Read-only corpus preflight: no LLM, embeddings, indexing or application credits."""
import argparse
import asyncio
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.chdir(Path(__file__).resolve().parents[1])  # Settings reads backend/.env.

from sqlalchemy import select  # noqa: E402

from app.core.database import AsyncSessionLocal  # noqa: E402
from app.core.models import User  # noqa: E402
from app.evaluation.config import ExperimentConfig  # noqa: E402
from app.evaluation.scope import prepare_evaluation_scope  # noqa: E402


async def check(username):
    async with AsyncSessionLocal() as session:
        owner = await session.scalar(select(User.id).where(
            User.username == username, User.is_admin.is_(True), User.is_active.is_(True),
        ))
    if owner is None:
        raise ValueError("找不到启用的管理员账号")
    for count in (3, 20):
        path = Path(__file__).resolve().parents[1] / f"app/evaluation/public_regression_{count}.json"
        config = ExperimentConfig(experiment_name="preflight-only", baseline={"name": "check"},
                                  document_scope="public", test_dataset_path=str(path))
        scope = await prepare_evaluation_scope(owner_id=str(owner), config=config)
        print(f"{count} 题通过：公共文档 {len(scope.document_ids)} 份；原文哈希、分块版本和索引签名一致。")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--username", default="career_admin")
    args = parser.parse_args()
    try:
        asyncio.run(check(args.username))
    except ValueError as exc:
        parser.exit(1, str(exc) + "\n")
