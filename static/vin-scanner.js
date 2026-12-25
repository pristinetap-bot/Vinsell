(() => {
    "use strict";

    const dialog = document.querySelector(".vin-scanner-dialog");
    const status = dialog.querySelector(".vin-scanner-status");
    const view = dialog.querySelector(".vin-scanner-view");
    const actionsTemplate = document.getElementById("vin-scanner-actions");
    const vinPattern = /^[A-HJ-NPR-Z0-9]{17}$/;
    let activeScan = null;
    let decoderPromise = null;

    function readBarcode(text) {
        const value = text.trim().toUpperCase().replace(/^\*|\*$/g, "");
        // Code 39 vehicle labels can prefix the VIN with the data identifier I.
        const vin = value.length === 18 && value.startsWith("I") ? value.slice(1) : value;
        if (vinPattern.test(vin)) return vin;

        // Some QR payloads identify a VIN alongside other fields.
        const candidates = new Set([...value.matchAll(
            /(?:^|[^A-Z0-9])VIN\s*[:=]\s*([A-HJ-NPR-Z0-9]{17})(?![A-Z0-9])/g
        )].map((match) => match[1]));
        return candidates.size === 1 ? [...candidates][0] : "";
    }

    function loadDecoder() {
        if (!decoderPromise) {
            decoderPromise = new Promise((resolve, reject) => {
                const script = document.createElement("script");
                script.src = "https://cdn.jsdelivr.net/npm/@zxing/browser@0.2.1/umd/zxing-browser.min.js";
                script.integrity = "sha384-HRtzk9lZgkbSgvUyQrnfC/GxiXZgwaNyD7hC9wcXlsBpDhkS80ISl73juef2FRuf";
                script.crossOrigin = "anonymous";
                script.onload = () => {
                    if (window.ZXingBrowser?.BrowserMultiFormatReader) {
                        resolve(window.ZXingBrowser.BrowserMultiFormatReader);
                    } else {
                        reject(new Error("Scanner unavailable"));
                    }
                };
                script.onerror = () => reject(new Error("Scanner unavailable"));
                document.head.appendChild(script);
            }).catch((error) => {
                decoderPromise = null;
                throw error;
            });
        }
        return decoderPromise;
    }

    function stopTracks(stream) {
        stream?.getTracks().forEach((track) => track.stop());
    }

    async function stopDecoder(controls) {
        try {
            await controls?.stop();
        } catch {
            // The camera tracks are stopped independently of decoder cleanup.
        }
    }

    function stopScan() {
        const scan = activeScan;
        activeScan = null;
        if (scan) {
            stopDecoder(scan.controls);
            stopTracks(scan.stream);
            scan.video.srcObject = null;
            scan.video.remove();
        }
        if (dialog.open) dialog.close();
    }

    function cameraMessage(error) {
        if (error.name === "NotAllowedError" || error.name === "SecurityError") {
            return "Camera access was blocked. Allow access in your browser settings or type the VIN.";
        }
        if (error.name === "NotFoundError" || error.name === "NotReadableError") {
            return "The camera is unavailable. Try closing other camera apps or type the VIN.";
        }
        return "The scanner couldn’t start. Try again or enter the VIN manually.";
    }

    async function startScan(input, note) {
        if (!window.isSecureContext || !navigator.mediaDevices?.getUserMedia) {
            note.textContent = "Open this page over HTTPS in a camera-enabled browser to scan, or type the VIN.";
            return;
        }
        if (!dialog.showModal) {
            note.textContent = "Camera scanning is unavailable in this browser. Enter the VIN manually.";
            return;
        }
        if (activeScan) return;

        note.textContent = "";
        status.textContent = "Opening the camera…";
        const video = document.createElement("video");
        video.muted = true;
        video.autoplay = true;
        video.playsInline = true;
        view.prepend(video);
        const scan = { video };
        activeScan = scan;
        dialog.showModal();

        try {
            // Ask for permission directly from the tap. A late permission result
            // must release its tracks even if the customer already closed the dialog.
            const camera = navigator.mediaDevices.getUserMedia({
                audio: false,
                video: { facingMode: { ideal: "environment" }, width: { ideal: 1280 } },
            }).then((stream) => {
                if (activeScan === scan) scan.stream = stream;
                else stopTracks(stream);
                return stream;
            });
            const [Reader, stream] = await Promise.all([loadDecoder(), camera]);
            if (activeScan !== scan) return;

            status.textContent = "Scanning. Hold steady and move closer if needed.";
            const controls = await new Reader().decodeFromStream(stream, video, (result) => {
                if (activeScan !== scan || !result) return;
                const vin = readBarcode(result.getText());
                if (!vin) {
                    status.textContent = "This barcode doesn’t contain a clear VIN. Try the vehicle label.";
                    return;
                }
                stopScan();
                input.value = vin;
                input.dispatchEvent(new Event("input", { bubbles: true }));
                note.textContent = "VIN scanned. Check it against the vehicle label.";
            });

            if (activeScan === scan) scan.controls = controls;
            else stopDecoder(controls);
        } catch (error) {
            if (activeScan === scan) {
                stopScan();
                note.textContent = cameraMessage(error);
            }
        }
    }

    dialog.querySelector(".vin-scanner-close").addEventListener("click", stopScan);
    dialog.addEventListener("cancel", (event) => {
        event.preventDefault();
        stopScan();
    });
    window.addEventListener("pagehide", stopScan);
    document.addEventListener("visibilitychange", () => {
        if (document.hidden) stopScan();
    });

    for (const container of document.querySelectorAll("[data-vin-scanner]")) {
        const input = container.querySelector('input[name="vin"]');
        if (!input) continue;
        const actions = actionsTemplate.content.firstElementChild.cloneNode(true);
        const open = actions.querySelector(".vin-scanner-camera");
        const copy = actions.querySelector(".vin-scanner-copy");
        const note = actions.querySelector(".vin-scanner-note");
        const normalizedVin = () => input.value.trim().toUpperCase();
        const update = () => {
            copy.hidden = !vinPattern.test(normalizedVin());
            note.textContent = "";
        };
        input.after(actions);
        update();
        input.addEventListener("input", update);
        open.addEventListener("click", () => startScan(input, note));
        copy.addEventListener("click", async () => {
            const vin = normalizedVin();
            if (!vinPattern.test(vin)) return;
            try {
                await navigator.clipboard.writeText(vin);
                note.textContent = "VIN copied.";
            } catch (error) {
                input.focus();
                input.select();
                note.textContent = "VIN selected. Use your device’s Copy command.";
            }
        });
    }
})();
