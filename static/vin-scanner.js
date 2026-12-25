(() => {
    "use strict";

    const dialog = document.querySelector(".vin-scanner-dialog");
    const status = dialog.querySelector(".vin-scanner-status");
    const view = dialog.querySelector(".vin-scanner-view");
    const actionsTemplate = document.getElementById("vin-scanner-actions");
    const vinPattern = /^[A-HJ-NPR-Z0-9]{17}$/;
    const rotations = [0, 1, 2, 3];
    const cameraInterval = 150;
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

    function stopScan() {
        const scan = activeScan;
        activeScan = null;
        if (scan) {
            clearTimeout(scan.timer);
            stopTracks(scan.stream);
            scan.video.pause();
            scan.video.srcObject = null;
            scan.video.remove();
        }
        if (dialog.open) dialog.close();
    }

    function cameraMessage(error) {
        if (error.name === "NotAllowedError" || error.name === "SecurityError") {
            return "Camera access was blocked. Allow access in browser settings, scan a photo, or type the VIN.";
        }
        if (error.name === "NotFoundError" || error.name === "NotReadableError") {
            return "The camera is unavailable. Try scanning a photo or enter the VIN manually.";
        }
        return "Live scanning couldn’t start. Try a photo or enter the VIN manually.";
    }

    function makeFrameDecoder(reader) {
        const canvas = document.createElement("canvas");
        const context = canvas.getContext("2d", { willReadFrequently: true });
        if (!context) throw new Error("Image processing is unavailable");

        return (source, sourceWidth, sourceHeight, quarterTurns, maxSide) => {
            const scale = Math.min(1, maxSide / Math.max(sourceWidth, sourceHeight));
            const width = Math.max(1, Math.round(sourceWidth * scale));
            const height = Math.max(1, Math.round(sourceHeight * scale));
            const sideways = quarterTurns % 2 !== 0;
            const canvasWidth = sideways ? height : width;
            const canvasHeight = sideways ? width : height;
            if (canvas.width !== canvasWidth) canvas.width = canvasWidth;
            if (canvas.height !== canvasHeight) canvas.height = canvasHeight;
            context.setTransform(1, 0, 0, 1, 0, 0);
            context.translate(canvasWidth / 2, canvasHeight / 2);
            context.rotate(quarterTurns * Math.PI / 2);
            context.drawImage(source, -width / 2, -height / 2, width, height);
            try {
                return readBarcode(reader.decodeFromCanvas(canvas).getText());
            } catch {
                // No readable barcode in this orientation. Try the next one.
                return "";
            }
        };
    }

    function readImage(file) {
        const image = new Image();
        const source = URL.createObjectURL(file);
        return new Promise((resolve, reject) => {
            image.onload = () => resolve(image);
            image.onerror = reject;
            image.src = source;
        }).finally(() => URL.revokeObjectURL(source));
    }

    function fillVin(input, note, vin) {
        input.value = vin;
        input.dispatchEvent(new Event("input", { bubbles: true }));
        note.textContent = "VIN scanned. Check it against the vehicle label.";
    }

    async function scanPhoto(file, input, note, isCurrent) {
        if (file.size > 30 * 1024 * 1024) {
            note.textContent = "Choose a photo under 30 MB, or take a new one.";
            return;
        }
        note.textContent = "Reading the barcode from your photo…";
        let image;
        try {
            image = await readImage(file);
        } catch {
            if (isCurrent()) {
                note.textContent = "This photo couldn’t be opened. Try a JPEG or PNG, or take a new photo.";
            }
            return;
        }
        if (!isCurrent()) return;
        try {
            const Reader = await loadDecoder();
            if (!isCurrent()) return;
            const decodeFrame = makeFrameDecoder(new Reader());
            for (const rotation of rotations) {
                const vin = decodeFrame(image, image.naturalWidth, image.naturalHeight, rotation, 1920);
                if (vin) {
                    fillVin(input, note, vin);
                    return;
                }
                await new Promise((resolve) => setTimeout(resolve, 0));
                if (!isCurrent()) return;
            }
            note.textContent = "No VIN barcode found. Take a clearer, closer photo of the full barcode, or type the VIN.";
        } catch {
            if (isCurrent()) note.textContent = "Couldn’t read the photo. Try again or type the VIN.";
        }
    }

    async function startScan(input, note, photoInputs) {
        if (!window.isSecureContext || !navigator.mediaDevices?.getUserMedia) {
            note.textContent = "Live scanning requires HTTPS and camera access. You can still scan a photo or type the VIN.";
            return;
        }
        if (!dialog.showModal) {
            note.textContent = "Live scanning is unavailable in this browser. Scan a photo or type the VIN.";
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
        const scan = { video, photoInputs };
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

            video.srcObject = stream;
            await video.play();
            if (activeScan !== scan) return;

            status.textContent = "Scanning. Hold the full barcode steady and avoid glare.";
            const decodeFrame = makeFrameDecoder(new Reader());
            let rotation = 0;
            const scanFrame = () => {
                if (activeScan !== scan) return;
                if (video.readyState >= 2 && video.videoWidth && video.videoHeight) {
                    const vin = decodeFrame(video, video.videoWidth, video.videoHeight, rotation, 1280);
                    if (vin) {
                        stopScan();
                        fillVin(input, note, vin);
                        return;
                    }
                    rotation = (rotation + 1) % rotations.length;
                }
                scan.timer = setTimeout(scanFrame, cameraInterval);
            };
            scanFrame();
        } catch (error) {
            if (activeScan === scan) {
                stopScan();
                note.textContent = cameraMessage(error);
            }
        }
    }

    dialog.querySelector(".vin-scanner-close").addEventListener("click", stopScan);
    for (const source of ["capture", "file"]) {
        dialog.querySelector(`.vin-scanner-dialog-${source}`).addEventListener("click", () => {
            const photoInput = activeScan?.photoInputs[source];
            stopScan();
            photoInput?.click();
        });
    }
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
        const photoInputs = {
            capture: actions.querySelector(".vin-scanner-photo-capture"),
            file: actions.querySelector(".vin-scanner-photo-file"),
        };
        let photoAttempt = 0;
        const normalizedVin = () => input.value.trim().toUpperCase();
        const update = () => {
            photoAttempt++;
            copy.hidden = !vinPattern.test(normalizedVin());
            note.textContent = "";
        };
        input.after(actions);
        update();
        input.addEventListener("input", update);
        open.addEventListener("click", () => {
            photoAttempt++;
            startScan(input, note, photoInputs);
        });
        for (const photoInput of Object.values(photoInputs)) {
            photoInput.addEventListener("change", () => {
                const file = photoInput.files?.[0];
                photoInput.value = "";
                if (!file) return;
                const attempt = ++photoAttempt;
                scanPhoto(file, input, note, () => attempt === photoAttempt);
            });
        }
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
