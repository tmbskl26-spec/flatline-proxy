FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY proxy_server.py .
COPY fee_engine.py .
COPY proxy_upgrades.py .
COPY arb_side_guard_v8_4.py .
COPY edge_scanners_v8_5.py .
COPY hit_rate_gate_v8_6.py .
COPY backtester_v8_7.py .
COPY orderbook_v8_8.py .
COPY rules_diff_v8_10.py .
COPY ops_v9_0.py .
COPY analytics_v9_1.py .
COPY preflight_v9_2.py .
COPY game_dip_sim_v9_3.py .
COPY hedge_ev_v9_4.py .
COPY v9_6_quant.py .
COPY v9_9_edges.py .
COPY v9_15_research.py .
COPY mm_guards.py .
COPY kalshi_pro_stream.py .
COPY fair_value_research.py .
COPY team_lookup.py .
COPY kalshi_pro_router.py .
COPY v9_16_mm_desk.py .
COPY edgeforce_ports.py .
COPY index.html .
COPY kalshi_pro_relay.py .
COPY relay_runner.py .
EXPOSE 8000
CMD ["uvicorn", "proxy_server:app", "--host", "0.0.0.0", "--port", "8000"]
