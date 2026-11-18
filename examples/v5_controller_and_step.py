#!/usr/bin/env python3
"""
HDC-Claw v5.0: In-Process `HdcController`, Dual Grounding & Fused `step(..., observe_after=True)`.

Works with ANY AI agent or custom controller without any external LLM SDK dependencies.
"""

from hdc_claw import HdcController


def main():
    # Reuses last connected host/port & warm daemon (127.0.0.1:18710) if host/port are omitted.
    with HdcController() as ctrl:
        # 1. Single-session capture + dual grounding (`dumpLayout` + offline OpenCV UIED)
        obs = ctrl.observe(preset="fast", ground="auto")
        print(
            f"[observe] boxes={obs['box_count']} used_uied={obs['used_uied']} "
            f"cap={obs['capture_ms']}ms ground={obs['grounding_ms']}ms"
        )
        print(f"          raw={obs['screenshot_path']} annotated={obs['annotated_path']}")

        # 2. Execute action + settle + next snapshot + dumpLayout in ONE single-shot device pipeline
        if obs["targets"]:
            first_id = obs["targets"][0]["id"]
            res = ctrl.step({"action": "tap", "target_id": first_id}, observe_after=True)
            next_obs = res.get("next_observation") or {}
            print(
                f"[step]    ok={res['ok']} elapsed={res['elapsed_ms']}ms "
                f"next_boxes={next_obs.get('box_count')}"
            )

        # 3. CPU-only local re-grounding on existing screenshot (0 device round-trips)
        uied_only = ctrl.reground(obs, ground="uied")
        print(f"[reground] local boxes={uied_only['box_count']} (0 device calls)")


if __name__ == "__main__":
    main()
