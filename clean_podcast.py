#!/usr/bin/env python3
"""
Podcast Transcript Cleaner
Extracts YouTube transcripts and cleans them using Gemini Pro.
"""

import argparse
import os
import re
import subprocess
import sys
import tempfile
import urllib.request
import json
from pathlib import Path
from typing import Optional

from google import genai
from google.genai import types
from youtube_transcript_api import YouTubeTranscriptApi


def extract_video_id(url: str) -> str:
    """Extract video ID from various YouTube URL formats."""
    patterns = [
        r'(?:v=|/v/|youtu\.be/)([a-zA-Z0-9_-]{11})',
        r'(?:embed/)([a-zA-Z0-9_-]{11})',
        r'^([a-zA-Z0-9_-]{11})$',
    ]
    for pattern in patterns:
        match = re.search(pattern, url)
        if match:
            return match.group(1)
    raise Exception(f"Could not extract video ID from URL: {url}")


def get_video_info(url: str) -> dict:
    """Extract video title and ID from YouTube URL using oembed API."""
    video_id = extract_video_id(url)

    # Use YouTube's oembed API to get video title (no auth required)
    oembed_url = f"https://www.youtube.com/oembed?url=https://www.youtube.com/watch?v={video_id}&format=json"
    try:
        with urllib.request.urlopen(oembed_url) as response:
            data = json.loads(response.read().decode())
            return {"title": data.get("title", "Unknown Title"), "id": video_id}
    except Exception as e:
        raise Exception(f"Failed to get video info: {e}")


def get_video_duration(url: str) -> int:
    """Get video duration in seconds using yt-dlp."""
    result = subprocess.run(
        [
            "yt-dlp",
            "--print", "duration",
            "--skip-download",
            url,
        ],
        capture_output=True,
        text=True,
    )

    if result.returncode != 0:
        raise Exception(f"Failed to get video duration: {result.stderr}")

    try:
        duration = int(float(result.stdout.strip()))
        return duration
    except ValueError:
        raise Exception(f"Invalid duration format: {result.stdout}")


def estimate_transcription_cost(duration_seconds: int, model: str = "gemini-2.5-flash") -> dict:
    """
    Estimate cost for video transcription using Gemini.

    Args:
        duration_seconds: Video duration in seconds
        model: Gemini model to use

    Returns:
        dict with cost breakdown
    """
    # Video is processed at 258 tokens per second
    TOKENS_PER_SECOND = 258

    # Model pricing per 1M tokens (input, output)
    MODEL_PRICING = {
        "gemini-2.5-flash": (0.30, 1.20),
        "gemini-2.5-flash-lite": (0.10, 0.40),
        "gemini-2.5-pro": (1.25, 5.00),
    }

    if model not in MODEL_PRICING:
        model = "gemini-2.5-flash"

    input_price, output_price = MODEL_PRICING[model]

    # Calculate input tokens (video processing)
    input_tokens = duration_seconds * TOKENS_PER_SECOND
    input_cost = (input_tokens / 1_000_000) * input_price

    # Estimate output tokens (transcript is roughly 150 words per minute, ~200 tokens per minute)
    duration_minutes = duration_seconds / 60
    estimated_output_tokens = duration_minutes * 200
    output_cost = (estimated_output_tokens / 1_000_000) * output_price

    total_cost = input_cost + output_cost

    return {
        "duration_seconds": duration_seconds,
        "duration_minutes": round(duration_minutes, 1),
        "model": model,
        "input_tokens": input_tokens,
        "output_tokens": int(estimated_output_tokens),
        "input_cost": round(input_cost, 4),
        "output_cost": round(output_cost, 4),
        "total_cost": round(total_cost, 4),
    }


def transcribe_video_with_gemini(url: str, video_id: str, api_key: str, model: str = "gemini-2.5-flash") -> str:
    """
    Transcribe video using Gemini's video understanding capabilities.

    Args:
        url: YouTube video URL
        video_id: YouTube video ID
        api_key: Google AI API key
        model: Gemini model to use

    Returns:
        Transcript text
    """
    client = genai.Client(api_key=api_key)

    # Construct YouTube URL
    youtube_url = f"https://www.youtube.com/watch?v={video_id}"

    prompt = """Please provide a complete, accurate transcript of this video.

Requirements:
- Include all spoken content
- Use proper punctuation and capitalization
- For videos with multiple speakers, identify speakers and format as:
  **Speaker Name:** [their content]
- Add timestamp markers at natural breaks using [MM:SS] format
- Remove filler words (um, uh, like when excessive)
- Ensure sentences are grammatical
- Preserve the original meaning and substance

Return ONLY the transcript text, starting immediately with the content."""

    try:
        response = client.models.generate_content(
            model=model,
            contents=[
                types.Part.from_uri(
                    file_uri=youtube_url,
                    mime_type="video/mp4",
                ),
                prompt,
            ],
        )

        return response.text
    except Exception as e:
        raise Exception(f"Failed to transcribe video with Gemini: {e}")


def check_captions_available(url: str) -> bool:
    """Check if video has captions available."""
    with tempfile.TemporaryDirectory() as tmpdir:
        result = subprocess.run(
            [
                "yt-dlp",
                "--write-auto-sub",
                "--sub-lang", "en",
                "--skip-download",
                "--sub-format", "vtt",
                "-o", f"{tmpdir}/%(id)s.%(ext)s",
                url,
            ],
            capture_output=True,
            text=True,
        )

        if result.returncode != 0:
            return False

        # Check if subtitle files were created
        vtt_files = list(Path(tmpdir).glob("*.vtt"))
        return len(vtt_files) > 0


def extract_transcript(url: str) -> str:
    """Extract transcript from YouTube video using yt-dlp."""
    with tempfile.TemporaryDirectory() as tmpdir:
        # Download subtitles using yt-dlp
        result = subprocess.run(
            [
                "yt-dlp",
                "--write-auto-sub",
                "--sub-lang", "en",
                "--skip-download",
                "--sub-format", "vtt",
                "-o", f"{tmpdir}/%(id)s.%(ext)s",
                url,
            ],
            capture_output=True,
            text=True,
        )

        if result.returncode != 0:
            raise Exception(f"Failed to extract transcript: {result.stderr}")

        # Find the subtitle file
        vtt_files = list(Path(tmpdir).glob("*.vtt"))
        if not vtt_files:
            raise Exception("No transcript found for this video")

        vtt_file = vtt_files[0]

        # Parse VTT and extract text
        with open(vtt_file, "r", encoding="utf-8") as f:
            content = f.read()

        return parse_vtt(content)


def parse_vtt(vtt_content: str) -> str:
    """Parse VTT file and extract clean text."""
    lines = vtt_content.split("\n")
    text_lines = []
    seen_lines = set()

    for line in lines:
        # Skip headers, timestamps, and empty lines
        line = line.strip()
        if not line:
            continue
        if line.startswith("WEBVTT"):
            continue
        if line.startswith("Kind:") or line.startswith("Language:"):
            continue
        if re.match(r"^\d{2}:\d{2}", line):  # Timestamp line
            continue
        if re.match(r"^[\d\-:.\s>]+$", line):  # Cue identifier
            continue

        # Remove VTT formatting tags
        line = re.sub(r"<[^>]+>", "", line)
        line = re.sub(r"&nbsp;", " ", line)

        # Skip duplicates (auto-subs often repeat)
        if line not in seen_lines:
            seen_lines.add(line)
            text_lines.append(line)

    return " ".join(text_lines)


def generate_takeaways(transcript: str, video_title: str, api_key: str) -> str:
    """Generate top 5 takeaways from the transcript using Gemini."""
    client = genai.Client(api_key=api_key)

    prompt = f"""Read this transcript for "{video_title}" and extract the top 5 takeaways.

Each takeaway should be:
- One sentence, maximum 20 words
- Crisp and clear with minimum jargon
- A key insight, announcement, or important point from the video

Return ONLY a bullet list with exactly 5 items. Do not include any intro text like "Here are the takeaways" - just the bullet points.

TRANSCRIPT:
{transcript}"""

    response = client.models.generate_content(
        model="gemini-2.5-flash",
        contents=prompt,
    )
    return response.text


def clean_transcript_with_gemini(transcript: str, video_title: str, api_key: str) -> str:
    """Use Gemini Pro to clean up the transcript."""
    client = genai.Client(api_key=api_key)

    prompt = f"""Clean up this podcast transcript for "{video_title}".

Combine paragraphs from the same speaker, fix capitalization and punctuation, remove filler words like unnecessary "like"s "you know"s and "um"s, and remove repeated words. If there are names, use context clues to figure out who it is. Make sure all sentences are grammatical, but do not add new phrases/clauses/ideas of your own.

Split the transcript into natural paragraphs, where each paragraph is maximum 200 words.

For videos with multiple speakers:
- Include the bolded speaker's name and a colon before their section
- There should always be a line break between each speaker's section and the next (even if this results in short paragraphs)
- Never insert a chapter heading in the middle of a single speaker's section - only between speakers

After cleaning the transcript, add chapters to split up sections/themes. Give each chapter a bolded title and insert them into the transcript as subheaders (use ### markdown formatting). The title should be a single short sentence expressing the key takeaway of that chapter. Every chapter must contain at least 2 paragraphs.

Otherwise, modify the original substance the minimum amount. Make sure the transcript is complete and not missing chunks. Be very meticulous.

Return ONLY the cleaned transcript. Do not include any intro text like "Here's the cleaned transcript..." - just start directly with the first chapter heading and content.

TRANSCRIPT:
{transcript}"""

    response = client.models.generate_content(
        model="gemini-2.5-flash",
        contents=prompt,
    )
    return response.text


def sanitize_filename(title: str) -> str:
    """Convert video title to a safe filename."""
    # Remove or replace problematic characters
    safe = re.sub(r'[<>:"/\\|?*]', "", title)
    safe = re.sub(r"\s+", "_", safe)
    return safe[:100]  # Limit length


def process_video(url: str, api_key: str, progress_callback=None, use_video_transcription: bool = False, video_model: str = "gemini-2.5-flash") -> dict:
    """
    Process a YouTube video and return the cleaned transcript with takeaways.

    Args:
        url: YouTube video URL
        api_key: Google AI API key
        progress_callback: Optional callback function for progress updates
        use_video_transcription: If True, use Gemini video transcription instead of captions
        video_model: Gemini model to use for video transcription

    Returns:
        dict with keys: title, url, takeaways, transcript, markdown, filename
    """
    def update_progress(message):
        if progress_callback:
            progress_callback(message)

    update_progress("Getting video info...")
    info = get_video_info(url)

    if use_video_transcription:
        update_progress("Transcribing video with Gemini (this may take a few minutes)...")
        raw_transcript = transcribe_video_with_gemini(url, info["id"], api_key, video_model)
    else:
        update_progress("Extracting transcript...")
        raw_transcript = extract_transcript(url)

    update_progress("Cleaning transcript with Gemini...")
    transcript = clean_transcript_with_gemini(raw_transcript, info["title"], api_key)

    update_progress("Generating takeaways...")
    takeaways = generate_takeaways(transcript, info["title"], api_key)

    # Build markdown content with thumbnail
    thumbnail_url = f"https://img.youtube.com/vi/{info['id']}/maxresdefault.jpg"
    markdown = f"![Thumbnail]({thumbnail_url})\n\n"
    markdown += f"# {info['title']}\n\n"
    markdown += f"Source: {url}\n\n"
    markdown += "## Top Takeaways\n\n"
    markdown += takeaways
    markdown += "\n\n---\n\n"
    markdown += "## Full Transcript\n\n"
    markdown += transcript

    filename = f"{sanitize_filename(info['title'])}.md"

    return {
        "title": info["title"],
        "url": url,
        "takeaways": takeaways,
        "transcript": transcript,
        "markdown": markdown,
        "filename": filename,
    }


def main():
    parser = argparse.ArgumentParser(
        description="Extract and clean podcast transcripts from YouTube"
    )
    parser.add_argument("url", help="YouTube video URL")
    parser.add_argument(
        "-o", "--output",
        help="Output file path (default: auto-generated from video title)",
    )
    parser.add_argument(
        "--api-key",
        help="Google AI API key (or set GOOGLE_API_KEY env var)",
    )
    parser.add_argument(
        "--raw-only",
        action="store_true",
        help="Only extract raw transcript, don't clean with Gemini",
    )

    args = parser.parse_args()

    # Get API key
    api_key = args.api_key or os.environ.get("GOOGLE_API_KEY")
    if not api_key and not args.raw_only:
        print("Error: Google AI API key required. Set GOOGLE_API_KEY or use --api-key")
        print("Get your API key at: https://aistudio.google.com/apikey")
        sys.exit(1)

    try:
        # Get video info
        print("Getting video info...")
        info = get_video_info(args.url)
        print(f"Video: {info['title']}")

        # Extract transcript
        print("Extracting transcript...")
        transcript = extract_transcript(args.url)
        print(f"Extracted {len(transcript)} characters")

        if args.raw_only:
            final_transcript = transcript
            takeaways = ""
            suffix = "_raw"
        else:
            # Clean with Gemini
            print("Cleaning transcript with Gemini...")
            final_transcript = clean_transcript_with_gemini(
                transcript, info["title"], api_key
            )
            # Generate takeaways
            print("Generating takeaways...")
            takeaways = generate_takeaways(final_transcript, info["title"], api_key)
            suffix = ""

        # Determine output path
        if args.output:
            output_path = Path(args.output)
        else:
            filename = f"{sanitize_filename(info['title'])}{suffix}.md"
            output_path = Path.home() / "podcast-cleaner" / "transcripts" / filename

        # Ensure output directory exists
        output_path.parent.mkdir(parents=True, exist_ok=True)

        # Write output
        with open(output_path, "w", encoding="utf-8") as f:
            f.write(f"# {info['title']}\n\n")
            f.write(f"Source: {args.url}\n\n")
            if takeaways:
                f.write("## Top Takeaways\n\n")
                f.write(takeaways)
                f.write("\n\n")
            f.write("---\n\n")
            f.write("## Full Transcript\n\n")
            f.write(final_transcript)

        print(f"\nSaved to: {output_path}")

    except Exception as e:
        print(f"Error: {e}")
        sys.exit(1)


if __name__ == "__main__":
    main()
