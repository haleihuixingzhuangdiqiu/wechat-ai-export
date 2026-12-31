import Foundation
import Speech

// No permission prompts, asset installation requests or network recognition.
@main struct OfflineSpeech {
    static func finish(_ status: String, _ text: String = "") -> Never {
        let result: [String: Any] = ["status": status, "text": text, "final": status == "ok"]
        let bytes = (try? JSONSerialization.data(withJSONObject: result))
            ?? Data("{\"status\":\"unavailable\"}".utf8)
        FileHandle.standardOutput.write(bytes + Data([10]))
        exit(0)
    }

    static func main() async {
        guard CommandLine.arguments.count == 2,
              CommandLine.arguments[1].hasPrefix("/"),
              FileManager.default.isReadableFile(atPath: CommandLine.arguments[1]),
              #available(macOS 26, *),
              SFSpeechRecognizer.authorizationStatus() == .authorized else {
            finish("unavailable")
        }
        let locale = Locale(identifier: "zh-CN")
        let installed = await SpeechTranscriber.installedLocales
        guard installed.contains(where: { $0.identifier(.bcp47) == locale.identifier(.bcp47) }) else {
            finish("offline_model_missing")
        }
        guard let recognizer = SFSpeechRecognizer(locale: locale),
              recognizer.isAvailable, recognizer.supportsOnDeviceRecognition else {
            finish("unavailable")
        }
        let request = SFSpeechURLRecognitionRequest(url: URL(fileURLWithPath: CommandLine.arguments[1]))
        request.requiresOnDeviceRecognition = true
        request.shouldReportPartialResults = false
        request.taskHint = .dictation
        let task = recognizer.recognitionTask(with: request) { result, error in
            guard error == nil else { finish("unavailable") }
            guard let result, result.isFinal else { return }
            let text = result.bestTranscription.formattedString.trimmingCharacters(in: .whitespacesAndNewlines)
            guard !text.isEmpty, !result.bestTranscription.segments.isEmpty else { finish("empty") }
            guard Set(result.transcriptions.map(\.formattedString)).count == 1 else { finish("ambiguous") }
            finish("ok", text)
        }
        try? await Task.sleep(nanoseconds: 43_000_000_000)
        task.cancel()
        finish("unavailable")
    }
}
