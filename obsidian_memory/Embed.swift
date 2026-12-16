import Foundation
import NaturalLanguage

guard CommandLine.arguments.count == 2 else { exit(2) }
let language = NLLanguage(rawValue: CommandLine.arguments[1])
let data = FileHandle.standardInput.readDataToEndOfFile()
guard let text = String(data: data, encoding: .utf8),
      let model = NLEmbedding.sentenceEmbedding(for: language),
      let vector = model.vector(for: text),
      vector.allSatisfy({ $0.isFinite }) else { exit(3) }
FileHandle.standardOutput.write(try JSONEncoder().encode(vector))
