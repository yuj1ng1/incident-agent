from tools.logs import query_logs

result=query_logs("order-service")

for log in result.get("logs",[])[:10]:
    print(log["line"])
    