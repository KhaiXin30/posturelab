import cv2
import mediapipe as mp
import math
import time


# ============================================================
# USER SETTINGS
# ============================================================

MODEL_PATH = "pose_landmarker_lite.task"

# Camera:
# 1 = MacBook camera
# 0 = external Arducam
CAMERA_INDEX = 0

# Keep FALSE while you don't have the Pico
# Change to TRUE when Pico is connected
SERIAL_ENABLED = True

# Change this later to your actual Pico port
SERIAL_PORT = "/dev/cu.usbmodem1101"


BAUD_RATE = 9600


# ============================================================
# TIMING
# ============================================================

# Bad posture must continue before stem bends
BAD_CONFIRM_SECONDS = 1.5

# Bad posture must continue before petals close
PROLONGED_BAD_SECONDS = 8.0

# Good posture must continue before flower resets
RECOVERY_SECONDS = 3.0

# A good-posture blip shorter than this does NOT reset the bad timer
# (stops MediaPipe jitter from restarting the 8 s petal countdown)
BAD_RESET_GRACE_SECONDS = 1.0

# While the stem is bent, leaning to the OTHER side for this long
# switches the bend straight across (no need to sit up straight first)
DIRECTION_SWITCH_SECONDS = 1.0

# Frames used to learn your good posture
CALIBRATION_FRAMES = 60


# ============================================================
# POSTURE THRESHOLDS
# ============================================================

HEAD_THRESHOLD = 0.10
TORSO_THRESHOLD = 5.0

# Forward slouch: how much the ear-to-shoulder height may shrink
# (compared with your calibrated posture) before it counts as bad.
# 0.15 = 15 % shorter neck. Lower = more sensitive.
FORWARD_THRESHOLD = 0.15


# ============================================================
# DISPLAY
# ============================================================

# On-screen text colour (B, G, R). (0, 0, 0) = black
TEXT_COLOR = (0, 0, 0)

# On-screen wording for each direction. Only changes the text in the
# camera window; the code and servos still use LEFT / RIGHT as before.
DIRECTION_LABELS = {
    "LEFT": "RIGHT",
    "RIGHT": "LEFT",
    "FORWARD": "FORWARD"
}


# ============================================================
# SERVO STATES
#
# S1         = stem tendon, bends the stem LEFT  (see LEFT_STEM_SERVO)
# S4         = stem tendon, bends the stem RIGHT (see RIGHT_STEM_SERVO)
# S5         = stem tendon, bends the stem FORWARD (see FORWARD_STEM_SERVO)
# S2         = outer petal string  (0 = tight, 180 = loose)
# S3         = inner petal string  (0 = loose, 180 = pulls petals closed)
#
# Moves are sequenced (see build_servo_steps):
#   Closing: S2 -> 180 first (loosen outer), THEN S3 -> 180 (pull inner)
#   Opening: S3 -> 0   first (release inner), THEN S2 -> 0   (tighten outer)
#   S2 never moves while S1, S4 or S5 is above STEM_MAX_WHILE_S2_MOVES:
#   that stem servo is backed off first so the string doesn't snap.
#
# Only ONE of S1 / S4 / S5 pulls at a time: the way the user leans.
# ============================================================

# Seconds to wait between sequenced steps,
# so one servo finishes before the next starts
PETAL_STEP_SECONDS = 1.0

# Highest stem angle allowed (S1, S4 or S5) while S2 is moving
STEM_MAX_WHILE_S2_MOVES = 160
STEM_SERVOS_LIMITED_WHILE_S2_MOVES = ("S1", "S4", "S5")

STEM_SERVOS = ("S1", "S4", "S5")

# Which servo bends the stem toward each side.
# LEFT / RIGHT = the user's lean as seen in the camera window
# (the window is not mirrored). If the flower bends the wrong
# way, swap these two.
LEFT_STEM_SERVO = "S1"
RIGHT_STEM_SERVO = "S4"

# Which servo bends the stem forward (user slouching toward the camera)
FORWARD_STEM_SERVO = "S5"

STEM_SERVO_FOR_DIRECTION = {
    "LEFT": LEFT_STEM_SERVO,
    "RIGHT": RIGHT_STEM_SERVO,
    "FORWARD": FORWARD_STEM_SERVO
}

# Stem angle for the side that is pulling
STEM_BAD_ANGLE = 90
STEM_PROLONGED_ANGLE = 180

# Petal angles when the flower is closed
OUTER_PETAL_LOOSE = 180
INNER_PETAL_TIGHT = 180

# GOOD:
# Stem upright + flower open
GOOD_SERVOS = {
    "S1": 0,
    "S2": 0,
    "S3": 0,
    "S4": 0,
    "S5": 0
}


def bad_servos(direction, prolonged):
    """
    BAD:           stem bends toward `direction`, flower stays open
    PROLONGED BAD: stem bends further toward `direction` + petals close

    `direction` is "LEFT", "RIGHT" or "FORWARD".
    Only the stem servo for that direction pulls; the others stay at 0.
    """

    servos = GOOD_SERVOS.copy()

    stem_servo = STEM_SERVO_FOR_DIRECTION[direction]

    if prolonged:
        servos[stem_servo] = STEM_PROLONGED_ANGLE
        servos["S2"] = OUTER_PETAL_LOOSE
        servos["S3"] = INNER_PETAL_TIGHT
    else:
        servos[stem_servo] = STEM_BAD_ANGLE

    return servos


# ============================================================
# SERIAL SETUP
# ============================================================

ser = None

if SERIAL_ENABLED:

    import serial

    try:
        ser = serial.Serial(
            SERIAL_PORT,
            BAUD_RATE,
            timeout=1
        )

        time.sleep(2)

        print("Connected to Pico:", SERIAL_PORT)

    except Exception as e:

        print("Could not connect to Pico:")
        print(e)

        ser = None


# Last command actually written to the Pico
last_sent_targets = None

# Final target of the current sequence
goal_targets = None

# Commands still waiting to be sent, and when the next one is due
pending_steps = []
next_step_time = 0.0


def build_servo_steps(current, target):
    """
    Split a move into ordered steps so the petal strings
    never fight each other.
    """

    if current is None:
        return [target.copy()]

    steps = []
    start = current

    # Switching sides: let the old stem tendon go slack
    # before the new one pulls
    released = release_old_stem_side(current, target)

    if released is not None:
        steps.append(released)
        start = released

    steps += order_petal_steps(start, target)

    return protect_stem_during_s2(
        current,
        steps
    )


def release_old_stem_side(current, target):
    """
    If one stem side loosens while another side tightens,
    return a step where only the loosening happens.
    Otherwise return None.
    """

    sides = tuple(STEM_SERVO_FOR_DIRECTION.values())

    loosening = [
        n for n in sides if target[n] < current[n]
    ]

    tightening = [
        n for n in sides if target[n] > current[n]
    ]

    if not loosening or not tightening:
        return None

    released = current.copy()

    for n in loosening:
        released[n] = target[n]

    return released


def order_petal_steps(current, target):
    """
    Closing: loosen outer (S2) before pulling inner (S3).
    Opening: release inner (S3) before tightening outer (S2).
    """

    petals_change = (
        current["S2"] != target["S2"]
        or
        current["S3"] != target["S3"]
    )

    if not petals_change:
        return [target.copy()]

    # Step 1: stem moves, plus the petal servo that has to go first
    first = current.copy()

    for name in STEM_SERVOS:
        first[name] = target[name]

    closing = target["S3"] > current["S3"]

    if closing:
        # Loosen the outer string before pulling the inner one
        first["S2"] = target["S2"]
    else:
        # Release the inner string before tightening the outer one
        first["S3"] = target["S3"]

    steps = [first, target.copy()]

    if steps[0] == steps[1]:
        steps = [target.copy()]

    return steps


def protect_stem_during_s2(current, steps):
    """
    Whenever S2 moves, S1, S4 and S5 must be at or below
    STEM_MAX_WHILE_S2_MOVES.
    If one is already above it, back it off in its own step first.
    If the sequence ends with it above the limit, restore it last.
    """

    limit = STEM_MAX_WHILE_S2_MOVES
    limited = STEM_SERVOS_LIMITED_WHILE_S2_MOVES

    safe_steps = []
    prev = current

    for step in steps:

        s2_moves = step["S2"] != prev["S2"]

        if s2_moves and any(prev[n] > limit for n in limited):
            backed_off = prev.copy()
            for n in limited:
                backed_off[n] = min(prev[n], limit)
            safe_steps.append(backed_off)

        if s2_moves and any(step[n] > limit for n in limited):
            capped = step.copy()
            for n in limited:
                capped[n] = min(step[n], limit)
            safe_steps.append(capped)
        else:
            safe_steps.append(step.copy())

        prev = step

    final = steps[-1]

    if safe_steps[-1] != final:
        safe_steps.append(final.copy())

    # Drop steps that repeat the one before them
    result = []

    for step in safe_steps:
        if not result or result[-1] != step:
            result.append(step)

    return result


def send_servo_targets(servos, force=False):
    """
    Queue a new servo target. The first step is sent right away;
    any later step is sent by process_servo_queue().

    force=True always sends, even if this target was already sent
    (used for calibration so every servo is really at 0).
    """

    global goal_targets, pending_steps

    # Don't repeatedly queue the same target
    if servos == goal_targets and not force:
        return

    goal_targets = servos.copy()

    pending_steps = build_servo_steps(
        last_sent_targets,
        servos
    )

    # If a step was sent less than PETAL_STEP_SECONDS ago,
    # wait for it to finish before starting the new sequence
    process_servo_queue()


def process_servo_queue():
    """
    Call every frame. Sends the next queued step once its delay is up.
    """

    global pending_steps, next_step_time

    if not pending_steps:
        return

    if time.monotonic() < next_step_time:
        return

    write_servo_command(
        pending_steps.pop(0)
    )

    next_step_time = (
        time.monotonic()
        +
        PETAL_STEP_SECONDS
    )


def write_servo_command(servos):

    global last_sent_targets

    command = (
        f"{servos['S1']},"
        f"{servos['S2']},"
        f"{servos['S3']},"
        f"{servos['S4']},"
        f"{servos['S5']}\n"
    )

    if SERIAL_ENABLED and ser is not None:

        ser.write(command.encode())

        print(
            "Sent to Pico:",
            command.strip()
        )

    else:

        print(
            "SIMULATED:",
            command.strip()
        )

    last_sent_targets = servos.copy()


# ============================================================
# MEDIAPIPE SETUP
# ============================================================

BaseOptions = mp.tasks.BaseOptions

PoseLandmarker = (
    mp.tasks.vision.PoseLandmarker
)

PoseLandmarkerOptions = (
    mp.tasks.vision.PoseLandmarkerOptions
)

RunningMode = (
    mp.tasks.vision.RunningMode
)


options = PoseLandmarkerOptions(

    base_options=BaseOptions(
        model_asset_path=MODEL_PATH
    ),

    running_mode=RunningMode.VIDEO,

    num_poses=1,

    min_pose_detection_confidence=0.5,

    min_pose_presence_confidence=0.5,

    min_tracking_confidence=0.5
)


# ============================================================
# CAMERA
# ============================================================

camera = cv2.VideoCapture(
    CAMERA_INDEX
)

if not camera.isOpened():

    print("ERROR: Cannot open camera")

    exit()


# ============================================================
# VARIABLES
# ============================================================

baseline_head = None
baseline_torso = None
baseline_neck = None

calibrating = False
calibration_data = []

bad_start_time = None
good_start_time = None

# Lean during the current bad stretch (+ = right, - = left)
lean_total = 0.0

# Forward slouch during the current bad stretch
forward_total = 0.0

# Side the stem is bent to: None, "LEFT", "RIGHT" or "FORWARD".
# Locked when the stem first bends, cleared when the flower resets.
bend_direction = None

# When the user started leaning to the other side of the bend
switch_start_time = None

current_state = "GOOD"

servo_targets = GOOD_SERVOS.copy()

flower_state = "UPRIGHT + OPEN"


# ============================================================
# POSTURE CALCULATION
# ============================================================

def calculate_posture(
    ear,
    shoulder,
    hip
):

    torso_length = math.sqrt(
        (shoulder.x - hip.x) ** 2
        +
        (shoulder.y - hip.y) ** 2
    )

    if torso_length < 0.001:

        return None, None


    # Head position relative to shoulder
    head_offset = (
        ear.x - shoulder.x
    ) / torso_length


    # Shoulder-to-hip angle
    torso_angle = math.degrees(

        math.atan2(

            shoulder.x - hip.x,

            hip.y - shoulder.y
        )
    )


    return (
        head_offset,
        torso_angle
    )


def calculate_neck_ratio(landmarks):
    """
    How high the ears sit above the shoulders, divided by
    shoulder width (so moving closer to the camera doesn't matter).
    Slouching forward drops the head toward the shoulders,
    so this number gets smaller.
    """

    left_ear = landmarks[7]
    right_ear = landmarks[8]
    left_shoulder = landmarks[11]
    right_shoulder = landmarks[12]

    shoulder_width = math.sqrt(
        (left_shoulder.x - right_shoulder.x) ** 2
        +
        (left_shoulder.y - right_shoulder.y) ** 2
    )

    if shoulder_width < 0.001:

        return None

    ear_y = (left_ear.y + right_ear.y) / 2

    shoulder_y = (left_shoulder.y + right_shoulder.y) / 2

    return (shoulder_y - ear_y) / shoulder_width


# ============================================================
# DRAW SERVO STATUS
# ============================================================

def draw_servo_status(
    frame,
    servos,
    start_y=280
):

    y = start_y

    for servo, angle in servos.items():

        cv2.putText(
            frame,
            f"{servo}: {angle} deg",
            (20, y),

            cv2.FONT_HERSHEY_SIMPLEX,

            0.6,

            TEXT_COLOR,

            2
        )

        y += 27


# ============================================================
# START
# ============================================================

with PoseLandmarker.create_from_options(
    options
) as landmarker:


    print("")
    print("==============================")
    print("POSTURE FLOWER")
    print("==============================")
    print("")
    print("C = Calibrate good posture")
    print("Q = Quit")
    print("")


    # Start with every servo at 0
    send_servo_targets(
        GOOD_SERVOS,
        force=True
    )


    while True:

        # Send the next sequenced servo step when it is due
        process_servo_queue()

        success, frame = camera.read()

        if not success:

            print("Camera failed")

            break


        # ====================================================
        # MEDIAPIPE
        # ====================================================

        rgb_frame = cv2.cvtColor(
            frame,
            cv2.COLOR_BGR2RGB
        )


        mp_image = mp.Image(

            image_format=mp.ImageFormat.SRGB,

            data=rgb_frame
        )


        timestamp_ms = (
            time.monotonic_ns()
            // 1_000_000
        )


        result = landmarker.detect_for_video(

            mp_image,

            timestamp_ms
        )


        # ====================================================
        # DEFAULT DISPLAY VALUES
        # ====================================================

        posture_text = (
            "NO PERSON DETECTED"
        )

        head_change = None

        torso_change = None

        forward_change = None

        bad_duration = 0

        recovery_duration = 0


        # ====================================================
        # PERSON DETECTED
        # ====================================================

        if result.pose_landmarks:

            landmarks = (
                result.pose_landmarks[0]
            )


            # ------------------------------------------------
            # PICK LEFT OR RIGHT SIDE
            #
            # 7  left ear
            # 8  right ear
            # 11 left shoulder
            # 12 right shoulder
            # 23 left hip
            # 24 right hip
            # ------------------------------------------------

            left_visibility = (

                landmarks[7].visibility
                +
                landmarks[11].visibility
                +
                landmarks[23].visibility
            )


            right_visibility = (

                landmarks[8].visibility
                +
                landmarks[12].visibility
                +
                landmarks[24].visibility
            )


            if (
                left_visibility
                >=
                right_visibility
            ):

                ear = landmarks[7]

                shoulder = landmarks[11]

                hip = landmarks[23]


            else:

                ear = landmarks[8]

                shoulder = landmarks[12]

                hip = landmarks[24]


            # ------------------------------------------------
            # CALCULATE POSTURE
            # ------------------------------------------------

            head_offset, torso_angle = (
                calculate_posture(
                    ear,
                    shoulder,
                    hip
                )
            )


            neck_ratio = calculate_neck_ratio(
                landmarks
            )


            if (
                head_offset is not None
                and
                neck_ratio is not None
            ):


                # ============================================
                # DRAW LANDMARKS
                # ============================================

                height, width, _ = (
                    frame.shape
                )


                ear_point = (

                    int(ear.x * width),

                    int(ear.y * height)
                )


                shoulder_point = (

                    int(shoulder.x * width),

                    int(shoulder.y * height)
                )


                hip_point = (

                    int(hip.x * width),

                    int(hip.y * height)
                )


                cv2.circle(
                    frame,
                    ear_point,
                    8,
                    (255, 255, 255),
                    -1
                )


                cv2.circle(
                    frame,
                    shoulder_point,
                    8,
                    (255, 255, 255),
                    -1
                )


                cv2.circle(
                    frame,
                    hip_point,
                    8,
                    (255, 255, 255),
                    -1
                )


                cv2.line(
                    frame,
                    ear_point,
                    shoulder_point,
                    (255, 255, 255),
                    2
                )


                cv2.line(
                    frame,
                    shoulder_point,
                    hip_point,
                    (255, 255, 255),
                    2
                )


                # ============================================
                # CALIBRATION
                # ============================================

                if calibrating:

                    calibration_data.append(
                        (
                            head_offset,
                            torso_angle,
                            neck_ratio
                        )
                    )


                    posture_text = (

                        "CALIBRATING "

                        f"{len(calibration_data)}"

                        f"/{CALIBRATION_FRAMES}"
                    )


                    if (
                        len(calibration_data)
                        >=
                        CALIBRATION_FRAMES
                    ):

                        baseline_head = sum(

                            value[0]

                            for value
                            in calibration_data

                        ) / len(
                            calibration_data
                        )


                        baseline_torso = sum(

                            value[1]

                            for value
                            in calibration_data

                        ) / len(
                            calibration_data
                        )


                        baseline_neck = sum(

                            value[2]

                            for value
                            in calibration_data

                        ) / len(
                            calibration_data
                        )


                        calibrating = False

                        bad_start_time = None

                        lean_total = 0.0

                        forward_total = 0.0

                        bend_direction = None

                        switch_start_time = None

                        good_start_time = None

                        current_state = "GOOD"

                        servo_targets = (
                            GOOD_SERVOS.copy()
                        )

                        flower_state = (
                            "UPRIGHT + OPEN"
                        )


                        # Make sure every servo is at 0
                        send_servo_targets(
                            servo_targets,
                            force=True
                        )


                        print("")
                        print(
                            "Calibration complete"
                        )

                        print(
                            "Baseline head:",
                            round(
                                baseline_head,
                                3
                            )
                        )

                        print(
                            "Baseline torso:",
                            round(
                                baseline_torso,
                                2
                            )
                        )

                        print(
                            "Baseline neck:",
                            round(
                                baseline_neck,
                                3
                            )
                        )

                        print("")


                # ============================================
                # NORMAL POSTURE DETECTION
                # ============================================

                elif baseline_head is not None:


                    # Signed shifts: + = toward the RIGHT of the camera image
                    head_shift = (
                        head_offset
                        -
                        baseline_head
                    )

                    torso_shift = (
                        torso_angle
                        -
                        baseline_torso
                    )

                    # + = neck got shorter (slouching forward)
                    # - = sitting taller than calibrated (fine)
                    forward_shift = (
                        baseline_neck
                        -
                        neck_ratio
                    ) / baseline_neck

                    head_change = abs(head_shift)

                    torso_change = abs(torso_shift)

                    forward_change = forward_shift


                    # Which way the user is leaning this frame.
                    # Each shift is scaled by its threshold so head,
                    # torso and forward slouch count equally.
                    lean_score = (
                        head_shift / HEAD_THRESHOLD
                        +
                        torso_shift / TORSO_THRESHOLD
                    )

                    forward_score = max(
                        0.0,
                        forward_shift / FORWARD_THRESHOLD
                    )

                    if forward_score > abs(lean_score):

                        lean_side = "FORWARD"

                    elif lean_score > 0:

                        lean_side = "RIGHT"

                    else:

                        lean_side = "LEFT"


                    posture_is_good = (

                        head_change
                        <
                        HEAD_THRESHOLD

                        and

                        torso_change
                        <
                        TORSO_THRESHOLD

                        and

                        forward_shift
                        <
                        FORWARD_THRESHOLD
                    )


                    # ========================================
                    # GOOD POSTURE
                    # ========================================

                    if posture_is_good:

                        posture_text = "GOOD"

                        # Start of the current good streak
                        if good_start_time is None:

                            good_start_time = (
                                time.monotonic()
                            )


                        good_duration = (

                            time.monotonic()
                            -
                            good_start_time
                        )


                        # Only a real good streak resets the bad timer,
                        # not a one-frame blip from MediaPipe jitter
                        if (
                            good_duration
                            >=
                            BAD_RESET_GRACE_SECONDS
                        ):

                            bad_start_time = None

                            lean_total = 0.0

                            forward_total = 0.0

                            switch_start_time = None


                        # Already good
                        if current_state == "GOOD":

                            servo_targets = (
                                GOOD_SERVOS.copy()
                            )

                            flower_state = (
                                "UPRIGHT + OPEN"
                            )


                        # Flower currently bent
                        else:

                            recovery_duration = good_duration


                            flower_state = (

                                "RECOVERING "

                                f"{recovery_duration:.1f}"

                                f"/{RECOVERY_SECONDS:.1f}s"
                            )


                            # -------------------------------
                            # GOOD FOR LONG ENOUGH
                            # -------------------------------

                            if (
                                recovery_duration
                                >=
                                RECOVERY_SECONDS
                            ):

                                current_state = "GOOD"

                                servo_targets = (
                                    GOOD_SERVOS.copy()
                                )

                                flower_state = (
                                    "UPRIGHT + OPEN"
                                )

                                good_start_time = None

                                bend_direction = None

                                switch_start_time = None


                                send_servo_targets(
                                    servo_targets
                                )


                    # ========================================
                    # BAD POSTURE
                    # ========================================

                    else:

                        posture_text = (
                            f"BAD - LEANING {DIRECTION_LABELS[lean_side]}"
                        )

                        # Cancel recovery
                        good_start_time = None

                        # Add up the lean over this bad stretch,
                        # so one noisy frame can't pick the side
                        lean_total += lean_score

                        forward_total += forward_score

                        if bad_start_time is None:

                            bad_start_time = (
                                time.monotonic()
                            )


                        bad_duration = (

                            time.monotonic()
                            -
                            bad_start_time
                        )


                        # Pick the side the first time the stem bends
                        if (
                            bend_direction is None
                            and
                            bad_duration
                            >=
                            BAD_CONFIRM_SECONDS
                        ):

                            if forward_total > abs(lean_total):

                                bend_direction = "FORWARD"

                            elif lean_total > 0:

                                bend_direction = "RIGHT"

                            else:

                                bend_direction = "LEFT"


                        # ------------------------------------
                        # SWITCH SIDES WHILE BENT
                        # Bad (right) -> bad (left / forward) directly,
                        # once the new side has held for
                        # DIRECTION_SWITCH_SECONDS
                        # ------------------------------------

                        if (
                            current_state in ("BAD", "PROLONGED_BAD")
                            and
                            bend_direction is not None
                        ):

                            if lean_side == bend_direction:

                                switch_start_time = None

                            else:

                                if switch_start_time is None:

                                    switch_start_time = (
                                        time.monotonic()
                                    )

                                if (
                                    time.monotonic()
                                    -
                                    switch_start_time
                                    >=
                                    DIRECTION_SWITCH_SECONDS
                                ):

                                    bend_direction = lean_side

                                    switch_start_time = None

                                    servo_targets = bad_servos(
                                        bend_direction,
                                        prolonged=(
                                            current_state
                                            ==
                                            "PROLONGED_BAD"
                                        )
                                    )

                                    send_servo_targets(
                                        servo_targets
                                    )


                        # ------------------------------------
                        # BAD < 1.5 seconds
                        # ------------------------------------

                        if (
                            bad_duration
                            <
                            BAD_CONFIRM_SECONDS
                        ):

                            if current_state == "GOOD":

                                flower_state = (
                                    "CHECKING POSTURE..."
                                )


                        # ------------------------------------
                        # BAD
                        # STEM BENDS
                        # ------------------------------------

                        elif (
                            bad_duration
                            <
                            PROLONGED_BAD_SECONDS
                        ):

                            if current_state != "BAD":

                                current_state = "BAD"

                                servo_targets = bad_servos(
                                    bend_direction,
                                    prolonged=False
                                )

                                send_servo_targets(
                                    servo_targets
                                )


                            flower_state = (
                                f"BENT {DIRECTION_LABELS[bend_direction]} + OPEN"
                            )


                        # ------------------------------------
                        # PROLONGED BAD
                        # STEM BENT + PETALS CLOSE
                        # ------------------------------------

                        else:

                            if (
                                current_state
                                !=
                                "PROLONGED_BAD"
                            ):

                                current_state = (
                                    "PROLONGED_BAD"
                                )

                                servo_targets = bad_servos(
                                    bend_direction,
                                    prolonged=True
                                )

                                send_servo_targets(
                                    servo_targets
                                )


                            flower_state = (
                                f"BENT {DIRECTION_LABELS[bend_direction]} + CLOSED"
                            )


                else:

                    posture_text = (
                        "PRESS C TO CALIBRATE"
                    )


        # ====================================================
        # DISPLAY
        # ====================================================

        cv2.putText(
            frame,
            f"POSTURE: {posture_text}",
            (20, 35),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.75,
            TEXT_COLOR,
            2
        )


        if head_change is not None:

            cv2.putText(
                frame,

                f"HEAD CHANGE: "
                f"{head_change:.3f}",

                (20, 70),

                cv2.FONT_HERSHEY_SIMPLEX,

                0.6,

                TEXT_COLOR,

                2
            )


        if torso_change is not None:

            cv2.putText(
                frame,

                f"TORSO CHANGE: "
                f"{torso_change:.1f} deg",

                (20, 100),

                cv2.FONT_HERSHEY_SIMPLEX,

                0.6,

                TEXT_COLOR,

                2
            )


        if forward_change is not None:

            cv2.putText(
                frame,

                f"FORWARD CHANGE: "
                f"{forward_change * 100:.0f}%",

                (20, 130),

                cv2.FONT_HERSHEY_SIMPLEX,

                0.6,

                TEXT_COLOR,

                2
            )


        cv2.putText(
            frame,

            f"BAD TIME: "
            f"{bad_duration:.1f} s",

            (20, 170),

            cv2.FONT_HERSHEY_SIMPLEX,

            0.6,

            TEXT_COLOR,

            2
        )


        cv2.putText(
            frame,

            f"FLOWER: "
            f"{flower_state}",

            (20, 205),

            cv2.FONT_HERSHEY_SIMPLEX,

            0.6,

            TEXT_COLOR,

            2
        )


        cv2.putText(
            frame,

            f"STATE: "
            f"{current_state}",

            (20, 240),

            cv2.FONT_HERSHEY_SIMPLEX,

            0.6,

            TEXT_COLOR,

            2
        )


        draw_servo_status(
            frame,
            servo_targets
        )


        cv2.putText(
            frame,

            "C = calibrate | Q = quit",

            (20, frame.shape[0] - 20),

            cv2.FONT_HERSHEY_SIMPLEX,

            0.55,

            TEXT_COLOR,

            1
        )


        cv2.imshow(
            "Posture Flower Prototype",
            frame
        )


        # ====================================================
        # KEYBOARD
        # ====================================================

        key = (
            cv2.waitKey(1)
            &
            0xFF
        )


        if (
            key == ord("c")
            or
            key == ord("C")
        ):

            print("")
            print(
                "Sit in your GOOD posture."
            )

            print(
                "Calibration starting..."
            )

            print("")


            calibration_data = []

            calibrating = True

            baseline_head = None

            baseline_torso = None

            baseline_neck = None

            bad_start_time = None

            lean_total = 0.0

            forward_total = 0.0

            bend_direction = None

            switch_start_time = None

            good_start_time = None

            current_state = "GOOD"

            servo_targets = (
                GOOD_SERVOS.copy()
            )

            flower_state = (
                "UPRIGHT + OPEN"
            )


            # Calibration started: every servo back to 0
            send_servo_targets(
                servo_targets,
                force=True
            )


        elif (
            key == ord("q")
            or
            key == ord("Q")
        ):

            break


# ============================================================
# CLEANUP
# ============================================================

camera.release()

cv2.destroyAllWindows()


if ser is not None:

    ser.close()