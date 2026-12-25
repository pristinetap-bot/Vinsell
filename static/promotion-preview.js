(() => {
    const reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)");
    const formatPrice = new Intl.NumberFormat("en-US", { style: "currency", currency: "USD" });

    function replaceClass(element, prefix, value) {
        for (const className of [...element.classList]) {
            if (className.startsWith(prefix)) element.classList.remove(className);
        }
        if (value) element.classList.add(prefix + value);
    }

    function setOptionalCopy(element, text) {
        element.textContent = text;
        element.hidden = text === "";
    }

    for (const preview of document.querySelectorAll("[data-promotion-editor-preview]")) {
        const form = preview.closest("form");
        const theme = form.querySelector("[data-style-theme]");
        const animation = form.querySelector("[data-style-animation]");
        const palette = form.querySelector("[data-style-palette]");
        const schedule = form.elements.schedule;
        const card = preview.querySelector("[data-promotion-preview]");
        const effect = preview.querySelector("[data-preview-effect]");
        const headline = preview.querySelector("[data-preview-title]");
        const priceLine = preview.querySelector("[data-preview-price]");
        const badge = preview.querySelector("[data-preview-badge]");
        const summary = preview.querySelector("[data-preview-description]");
        const replay = preview.querySelector("[data-preview-replay]");
        const calendarNote = preview.querySelector("[data-calendar-preview-note]");
        const ad = preview.dataset.promotionEditorPreview === "ad";
        const member = form.elements.pack?.value === "member";
        const adPreset = ad ? JSON.parse(preview.dataset.adPreset) : null;
        let nextFrame;

        function updateCopy() {
            if (ad) {
                const custom = form.elements.source.value === "custom";
                const text = (field) => custom ? form.elements["ad_" + field].value.trim() : adPreset[field];
                headline.textContent = text("title") || "Your headline";
                setOptionalCopy(badge, text("label") || "");
                setOptionalCopy(priceLine, text("price") || "");
                setOptionalCopy(summary, text("text") || "");
                preview.querySelector("[data-preview-action]").textContent = text("button") || "Learn more";
                return;
            }

            const { title, quantity, price, description } = form.elements;
            headline.textContent = title.value.trim() || (member ? "Member report pack" : "Holiday report bundle");
            priceLine.textContent = quantity.validity.valid && price.validity.valid
                ? `${quantity.valueAsNumber} reports for ${formatPrice.format(price.valueAsNumber)}`
                : "Enter a valid credit count and price";
            setOptionalCopy(summary, description.value.trim());
        }

        function replayAnimation() {
            cancelAnimationFrame(nextFrame);
            card.classList.remove("holiday-offer--visible");
            if (replay.disabled) return;
            nextFrame = requestAnimationFrame(() => {
                nextFrame = requestAnimationFrame(() => {
                    card.classList.add("holiday-offer--visible");
                });
            });
        }

        function updateAppearance() {
            const calendarTheme = schedule?.value === "automatic" ? preview.dataset.calendarTheme : "";
            const selectedTheme = [...theme.options].find((option) => option.value === calendarTheme)
                || theme.selectedOptions[0];
            const selectedEffect = animation.value === "auto" ? selectedTheme.dataset.effect : animation.value;
            const enabled = Boolean(selectedEffect && selectedEffect !== "none");
            replaceClass(card, "storefront-theme--", selectedTheme.value);
            replaceClass(card, "storefront-palette--", palette.value === "auto" ? "" : palette.value);
            replaceClass(effect, "promo-effect--", enabled ? selectedEffect : "");
            effect.hidden = !enabled;
            if (calendarNote) calendarNote.hidden = !calendarTheme;
            if (!ad) {
                badge.textContent = selectedTheme.value === "classic"
                    ? member ? "Member offer" : "Report bundle"
                    : calendarTheme ? preview.dataset.calendarLabel : selectedTheme.textContent.trim();
            }
            replay.disabled = !enabled || reducedMotion.matches;
            replayAnimation();
        }

        form.addEventListener("input", updateCopy);
        if (ad) form.elements.source.addEventListener("change", updateCopy);
        for (const control of [theme, animation, palette, schedule]) {
            control?.addEventListener("change", updateAppearance);
        }
        reducedMotion.addEventListener?.("change", updateAppearance);
        replay.addEventListener("click", replayAnimation);
        replay.hidden = false;
        updateCopy();
        updateAppearance();
    }
})();
