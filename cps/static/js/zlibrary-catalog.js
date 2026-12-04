document.querySelectorAll(".zlc-filter").forEach((filter) => {
    const inputs = [...filter.querySelectorAll('input[type="checkbox"]')];
    const value = filter.querySelector(".zlc-filter-value");
    filter.addEventListener("change", () => {
        value.textContent = inputs.filter((input) => input.checked)
            .map((input) => input.closest("label").textContent.trim()).join(", ") || value.dataset.all;
    });
    const finder = filter.querySelector(".zlc-filter-find");
    if (finder) {
        const search = finder.querySelector("input");
        finder.hidden = false;
        search.addEventListener("input", () => {
            const query = search.value.trim().toLocaleLowerCase();
            inputs.forEach((input) => {
                const label = input.closest("label");
                label.hidden = !`${label.textContent} ${input.value}`.toLocaleLowerCase().includes(query);
            });
        });
        search.addEventListener("keydown", (event) => {
            if (event.key === "Enter") event.preventDefault();
        });
    }
});

document.querySelectorAll(".zlc-import").forEach((form) => {
    const button = form.querySelector("button");
    const status = form.querySelector("[role=status]");
    if (button.disabled) return;

    form.addEventListener("submit", async (event) => {
        event.preventDefault();
        if (button.disabled) return;
        button.disabled = true;
        status.textContent = form.dataset.starting;
        const data = new FormData(form);
        const deadline = Date.now() + 180000;
        const controller = new AbortController();
        const timer = setTimeout(() => controller.abort(), 180000);
        let start = true;
        let confirmedQueue = false;
        try {
            while (true) {
                data.set("start", start ? "1" : "0");
                const response = await fetch(form.action, {
                    method: "POST",
                    headers: { Accept: "application/json" },
                    body: data,
                    signal: controller.signal,
                });
                const result = await response.json();
                status.textContent = result.message || form.dataset.failure;
                if (!response.ok) break;
                if (result.state === "ready" && result.book_url) {
                    const link = document.createElement("a");
                    link.className = button.className;
                    link.href = result.book_url;
                    link.textContent = form.dataset.open;
                    button.replaceWith(link);
                    return;
                }
                if (result.state === "queued") confirmedQueue = true;
                if (Date.now() >= deadline || !["queued", "waiting", "missing"].includes(result.state)) break;
                start = !confirmedQueue && result.state === "waiting";
                await new Promise((resolve) => setTimeout(resolve, 3500));
            }
        } catch {
            status.textContent = form.dataset.failure;
        } finally {
            clearTimeout(timer);
        }
        button.disabled = false;
    });
});
