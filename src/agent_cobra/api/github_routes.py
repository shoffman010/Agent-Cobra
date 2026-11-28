from fastapi import APIRouter, BackgroundTasks, status

router = APIRouter()


@router.post(
    "/webhook/github",
    status_code=status.HTTP_202_ACCEPTED
)
async def receive_github_webhook(
    payload: dict,
    background_tasks: BackgroundTasks
):
    background_tasks.add_task(process_pull_request, payload)

    return {"status": "accepted"}


def process_pull_request(payload: dict):
    print("Processing pull request:")
    print(payload)
