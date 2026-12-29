import Foundation
import Speech
import AVFoundation

// Offline speech transcription helper for macOS 26+ (SpeechAnalyzer + SpeechTranscriber)
// with fallback to on-device SFSpeechRecognizer. Supports cooperative cancellation on timeout
// and deduplicated asset installation.

@available(macOS 26.0, *)
private actor SpeechAssetCoordinator {
    static let shared = SpeechAssetCoordinator()
    private var preparedLocales: Set<String> = []

    func ensureAssetInstalled(for transcriber: SpeechTranscriber, locale: Locale) async throws {
        let key = locale.identifier(.bcp47)
        if preparedLocales.contains(key) { return }
        let installed = await SpeechTranscriber.installedLocales
        if installed.contains(where: { $0.identifier(.bcp47) == key }) {
            preparedLocales.insert(key)
            return
        }
        try Task.checkCancellation()
        if let req = try await AssetInventory.assetInstallationRequest(supporting: [transcriber]) {
            try await req.downloadAndInstall()
        }
        preparedLocales.insert(key)
    }
}

private final class LegacyTaskHolder: @unchecked Sendable {
    private let lock = NSLock()
    private var task: SFSpeechRecognitionTask?
    private var cancelled = false

    func set(_ t: SFSpeechRecognitionTask) {
        let shouldCancel: Bool = lock.withLock {
            task = t
            return cancelled
        }
        if shouldCancel {
            t.cancel()
        }
    }

    func cancel() {
        let t: SFSpeechRecognitionTask? = lock.withLock {
            cancelled = true
            return task
        }
        t?.cancel()
    }
}

private func transcribeWithLegacyRecognizer(url: URL, localeId: String) async throws -> String {
    try Task.checkCancellation()
    let locale = Locale(identifier: localeId)
    guard let recognizer = SFSpeechRecognizer(locale: locale) ?? SFSpeechRecognizer() else {
        throw NSError(domain: "WXHeadlessSpeech", code: 1, userInfo: [NSLocalizedDescriptionKey: "SFSpeechRecognizer unavailable"])
    }
    guard recognizer.isAvailable else {
        throw NSError(domain: "WXHeadlessSpeech", code: 2, userInfo: [NSLocalizedDescriptionKey: "SFSpeechRecognizer not available"])
    }
    let request = SFSpeechURLRecognitionRequest(url: url)
    request.shouldReportPartialResults = false
    if recognizer.supportsOnDeviceRecognition {
        request.requiresOnDeviceRecognition = true
    }

    let holder = LegacyTaskHolder()
    return try await withTaskCancellationHandler {
        try await withCheckedThrowingContinuation { cont in
            let stateLock = NSLock()
            var resumed = false
            let finish: (Result<String, Error>) -> Void = { res in
                let shouldResume = stateLock.withLock { () -> Bool in
                    if resumed { return false }
                    resumed = true
                    return true
                }
                if shouldResume {
                    cont.resume(with: res)
                }
            }

            let recTask = recognizer.recognitionTask(with: request) { result, error in
                if let error = error {
                    finish(.failure(error))
                    return
                }
                if let result = result, result.isFinal {
                    finish(.success(result.bestTranscription.formattedString))
                }
            }
            holder.set(recTask)
        }
    } onCancel: {
        holder.cancel()
    }
}

@available(macOS 26.0, *)
private func transcribeWithModernAnalyzer(url: URL, localeId: String) async throws -> String {
    try Task.checkCancellation()
    let desired = Locale(identifier: localeId)
    let locale = await SpeechTranscriber.supportedLocale(equivalentTo: desired) ?? desired
    let transcriber = SpeechTranscriber(locale: locale, preset: .transcription)

    try await SpeechAssetCoordinator.shared.ensureAssetInstalled(for: transcriber, locale: locale)
    try Task.checkCancellation()

    let audioFile = try AVAudioFile(forReading: url)
    let analyzer = SpeechAnalyzer(modules: [transcriber])

    return try await withTaskCancellationHandler {
        async let collected: String = {
            var chunks: [String] = []
            for try await res in transcriber.results {
                if res.isFinal {
                    let text = String(res.text.characters).trimmingCharacters(in: .whitespacesAndNewlines)
                    if !text.isEmpty {
                        chunks.append(text)
                    }
                }
            }
            return chunks.joined(separator: " ")
        }()

        do {
            if let lastSampleTime = try await analyzer.analyzeSequence(from: audioFile) {
                try await analyzer.finalizeAndFinish(through: lastSampleTime)
            } else {
                await analyzer.cancelAndFinishNow()
            }
            return try await collected
        } catch {
            await analyzer.cancelAndFinishNow()
            _ = try? await collected
            throw error
        }
    } onCancel: {
        Task {
            await analyzer.cancelAndFinishNow()
        }
    }
}

private func runTranscription(path: String, localeId: String) async -> (text: String?, error: String?) {
    let url = URL(fileURLWithPath: path)
    if #available(macOS 26.0, *) {
        do {
            let text = try await transcribeWithModernAnalyzer(url: url, localeId: localeId)
            return (text, nil)
        } catch is CancellationError {
            return (nil, "cancelled")
        } catch {
            if Task.isCancelled { return (nil, "cancelled") }
            do {
                let text = try await transcribeWithLegacyRecognizer(url: url, localeId: localeId)
                return (text, nil)
            } catch let fallbackErr {
                return (nil, "modern: \(error.localizedDescription); legacy: \(fallbackErr.localizedDescription)")
            }
        }
    } else {
        do {
            let text = try await transcribeWithLegacyRecognizer(url: url, localeId: localeId)
            return (text, nil)
        } catch {
            return (nil, error.localizedDescription)
        }
    }
}

@_cdecl("wxhl_transcribe_audio_file")
public func wxhl_transcribe_audio_file(
    _ cPath: UnsafePointer<CChar>?,
    _ cLocale: UnsafePointer<CChar>?,
    _ timeoutSeconds: Int32,
    _ outText: UnsafeMutablePointer<UnsafeMutablePointer<CChar>?>?,
    _ outError: UnsafeMutablePointer<UnsafeMutablePointer<CChar>?>?
) -> Int32 {
    outText?.pointee = nil
    outError?.pointee = nil
    guard let cPath = cPath else {
        outError?.pointee = strdup("null audio path")
        return -1
    }
    let path = String(cString: cPath)
    let localeId = (cLocale != nil && strlen(cLocale!) > 0) ? String(cString: cLocale!) : "zh-CN"

    let sem = DispatchSemaphore(value: 0)
    final class Box: @unchecked Sendable {
        let lock = NSLock()
        var text: String?
        var err: String?
        func set(_ t: String?, _ e: String?) {
            lock.withLock {
                text = t
                err = e
            }
        }
        func get() -> (String?, String?) {
            lock.withLock { (text, err) }
        }
    }
    let box = Box()

    let task = Task.detached(priority: .utility) {
        let (t, e) = await runTranscription(path: path, localeId: localeId)
        box.set(t, e)
        sem.signal()
    }

    let waitSec = max(5, Int(timeoutSeconds))
    let waited = sem.wait(timeout: .now() + .seconds(waitSec))
    if waited == .timedOut {
        task.cancel()
        // Wait briefly for cooperative cancellation cleanup before caller unlinks temp file
        _ = sem.wait(timeout: .now() + .seconds(2))
        outError?.pointee = strdup("speech transcription timed out")
        return -2
    }

    let (resultText, resultErr) = box.get()
    if let err = resultErr {
        outError?.pointee = strdup(err)
        return -3
    }
    outText?.pointee = strdup(resultText ?? "")
    return 0
}
