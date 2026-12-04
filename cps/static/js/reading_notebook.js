const copyStatus = document.getElementById("notebook-copy-status");

document.querySelectorAll(".notebook-text").forEach(element => {
    element.style.whiteSpace = "pre-wrap";
    element.style.overflowWrap = "anywhere";
});

document.querySelectorAll(".notebook-copy").forEach(button => {
    button.hidden = false;
    const label = button.textContent;
    let reset;
    function confirmCopy() {
        button.textContent = button.dataset.success;
        copyStatus.textContent = button.dataset.success;
        clearTimeout(reset);
        reset = setTimeout(() => {
            button.textContent = label;
            copyStatus.textContent = "";
        }, 1600);
    }
    button.addEventListener("click", async () => {
        const passage = document.getElementById(button.dataset.source);
        const value = Array.from(passage.children, element => element.textContent).join("\n\n");
        try {
            await navigator.clipboard.writeText(value);
            confirmCopy();
        } catch (error) {
            const selection = window.getSelection();
            const range = document.createRange();
            range.selectNodeContents(passage);
            selection.removeAllRanges();
            selection.addRange(range);
            if (document.execCommand("copy")) {
                selection.removeAllRanges();
                confirmCopy();
            }
        }
    });
});
