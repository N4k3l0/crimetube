import React from "react";
import { useCurrentFrame, useVideoConfig, interpolate } from "remotion";

/**
 * QuietBeat — holds a black frame or the last visible frame during narration pauses.
 * Music volume rises during these moments (handled by AudioMixer).
 * The visual is intentional silence — emptiness carries dramatic weight.
 */
export const QuietBeat: React.FC<{ holdLastFrame?: boolean }> = ({
  holdLastFrame = false,
}) => {
  const frame = useCurrentFrame();
  const { fps, durationInFrames } = useVideoConfig();

  // Gentle fade in from black at the start
  const fadeIn = interpolate(frame, [0, fps * 0.5], [0, 1], {
    extrapolateRight: "clamp",
  });

  // Gentle fade out to black at the end
  const fadeOut = interpolate(
    frame,
    [durationInFrames - fps * 0.5, durationInFrames],
    [1, 0],
    { extrapolateLeft: "clamp", extrapolateRight: "clamp" }
  );

  return (
    <div
      style={{
        width: "100%",
        height: "100%",
        backgroundColor: "#000",
        opacity: holdLastFrame ? 1 : fadeIn * fadeOut,
      }}
    />
  );
};
