def html_table(viz, env, args):
    headers = ["name", "age", "position", "salary"]
    data = [
        ["abc", 24, "ml eng", "90k"],
        ["pqr", 29, "backend dev", "110k"],
    ]
    viz.html_table(
        headers=headers, data=data, env=env, opts={"title": "employee table"}
    )


def table(viz, env, args):
    headers = ["Name", "Score", "City"]
    rows = [
        ["alpha", 92, "Delhi"],
        ["beta", 85, "Mumbai"],
        ["charlie", 78, "Pune"],
    ]
    viz.table(
        data=rows,
        headers=headers,
        env=env,
        opts={"title": "Leaderboard"},
    )


def table_csv(viz, env, args):
    headers = ["Run", "Delta", "Note"]
    rows = [
        ["alpha", -0.25, "=1+1"],
        ["beta", "+3", "-1+2"],
        ["gamma", "-1e-3", "@sum"],
        ["delta", "7.", "\n=1+1"],
    ]
    viz.table(
        data=rows,
        headers=headers,
        env=env,
        opts={"title": "CSV export"},
    )


def table_readonly(viz, env, args):
    headers = ["Run", "Converged", "Early stop"]
    rows = [
        ["alpha", True, False],
        ["beta", False, True],
    ]
    viz.table(
        data=rows,
        headers=headers,
        env=env,
        opts={"title": "Run status", "editable": False},
    )
