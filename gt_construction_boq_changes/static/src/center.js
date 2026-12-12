import { Component, proxy, useProps, onWillDestroy } from "@odoo/owl";
import { registry } from "@web/core/registry";
import { useService } from "@web/core/utils/hooks";
import { standardActionServiceProps } from "@web/webclient/actions/action_plugin";

export class ControlCenter extends Component {
    static template = "gt_construction_boq_changes.ControlCenter";
    props = useProps({ ...standardActionServiceProps });

    setup() {
        this.orm = useService("orm");
        this.action = useService("action");
        this.state = proxy({ filters: {}, order: "reference", page: 0, busy: true, error: false, data: null });
        this.version = 0;
        onWillDestroy(() => ++this.version);
        this.reload();
    }

    async reload(page = 0, drill = null) {
        const ticket = ++this.version;
        const s = this.state;
        s.busy = true;
        s.error = false;
        s.page = page;
        try {
            const result = await this.orm.call("gt.boq.contract", "control_center", [
                { ...s.filters }, page, s.order, drill,
            ]);
            if (ticket === this.version) {
                if (drill) {
                    await this.action.doAction(result);
                } else {
                    s.data = result;
                }
            }
        } catch {
            if (ticket === this.version) {
                s.error = true;
            }
        } finally {
            if (ticket === this.version) {
                s.busy = false;
            }
        }
    }

    filter(key, ev) {
        this.state.filters[key] = ev.target.value;
        this.reload();
    }

    sort(ev) {
        this.state.order = ev.target.value;
        this.reload();
    }

    reset() {
        this.state.filters = {};
        this.state.order = "reference";
        this.reload();
    }

    contract(id, model = "gt.boq.contract") {
        return this.action.doAction({
            type: "ir.actions.act_window", res_model: model, res_id: id, views: [[false, "form"]],
        });
    }
}
registry.category("actions").add("gt_boq.center", ControlCenter);

