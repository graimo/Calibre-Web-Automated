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
