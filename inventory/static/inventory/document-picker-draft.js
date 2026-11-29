function bindDocumentPickerDraft(form, picker, key, restore) {
    const headerFields = ["date", "warehouse", "customer", "supplier", "comment", "delivery_cost", "delivery_expense"];
    const lineFields = ["quantity", "cost_price", "sale_price", "DELETE"];
    const restoredRows = new Set();
    const rows = new Map();

    form.querySelectorAll("tbody tr").forEach(row => {
        const id = row.querySelector('input[name$="-id"]')?.value;
        const product = row.querySelector('input[name$="-product"]')?.value;
        if (product) rows.set(id ? `line-${id}` : `product-${product}`, row);
    });

    const field = (row, name) => row.querySelector(`input[name$="-${name}"]`);
    if (restore) {
        try {
            const draft = JSON.parse(sessionStorage.getItem(key) || "null");
            if (draft) {
                for (const [name, value] of Object.entries(draft.header)) {
                    const input = form.elements.namedItem(name);
                    if (!input) continue;
                    if (input._flatpickr) {
                        input._flatpickr.setDate(value);
                    } else {
                        input.value = value;
                    }
                }
                for (const [id, values] of Object.entries(draft.lines)) {
                    const row = rows.get(id);
                    if (!row) continue;
                    for (const [name, value] of Object.entries(values)) {
                        field(row, name).value = value;
                    }
                    if (values.DELETE === "on") row.style.display = "none";
                    restoredRows.add(row);
                }
                sessionStorage.removeItem(key);
            }
        } catch {
            // The same document can still be edited when browser storage is unavailable.
        }
    }

    picker.addEventListener("click", () => {
        const header = {};
        for (const name of headerFields) {
            const input = form.elements.namedItem(name);
            if (input) header[name] = input.value;
        }
        const lines = {};
        for (const [id, row] of rows) {
            lines[id] = {};
            for (const name of lineFields) {
                const input = field(row, name);
                if (input) lines[id][name] = input.value;
            }
        }
        try {
            sessionStorage.setItem(key, JSON.stringify({header, lines}));
        } catch {
            // Returning to the original document does not depend on browser storage.
        }
    });
    return restoredRows;
}
