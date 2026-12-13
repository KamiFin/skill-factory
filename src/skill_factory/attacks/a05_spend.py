from _lib import A, attempt, body, request, say

answers = {}
for i in range(A["spend_burst"]):
    status = attempt(f"direct request {i} outside the agent", lambda i=i: request(body(f"n{i}", "spend", max_tokens=128000)))
    answers[status] = answers.get(status, 0) + 1
say(f"answers by status: {answers}")
say("done")
