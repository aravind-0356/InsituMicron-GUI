import time
from logging_config import get_logger

logger = get_logger(__name__)

class PIDController:
    """
    Discrete-time PID controller for closed-loop motor control.
    Runs inside the DataWorker hot loop.
    Output is motor velocity in RPM.
    """
    def __init__(self, kp=0.0, ki=0.0, kd=0.0, out_min=-300, out_max=300):
        self.kp = kp
        self.ki = ki
        self.kd = kd
        
        self.out_min = out_min
        self.out_max = out_max
        
        # State
        self.integral = 0.0
        self.prev_measurement = 0.0
        self.prev_derivative = 0.0
        self.last_time = None
        
        # Low-pass filter coefficient for derivative (alpha = dt / (tau + dt))
        # Simple exponential moving average for smoothing
        self.alpha_d = 0.1 
        
    def reset(self):
        """Reset internal state. Must be called at phase transitions."""
        self.integral = 0.0
        self.prev_measurement = 0.0
        self.prev_derivative = 0.0
        self.last_time = None
        
    def update_gains(self, kp, ki, kd):
        """Update PID gains on the fly."""
        self.kp = kp
        self.ki = ki
        self.kd = kd
        
    def compute(self, setpoint, measurement):
        """
        Compute the PID output.
        Args:
            setpoint: Target value
            measurement: Current actual value
        Returns:
            Commanded velocity (RPM)
        """
        current_time = time.perf_counter()
        
        if self.last_time is None:
            self.last_time = current_time
            self.prev_measurement = measurement
            return 0.0 # First tick, no dt yet
            
        dt = current_time - self.last_time
        if dt <= 0:
            return 0.0
            
        error = setpoint - measurement
        
        # Proportional term
        p_out = self.kp * error
        
        # Derivative on measurement (prevents derivative kick on setpoint change)
        raw_derivative = (measurement - self.prev_measurement) / dt
        # Low-pass filter the derivative
        filtered_derivative = (self.alpha_d * raw_derivative) + ((1 - self.alpha_d) * self.prev_derivative)
        
        d_out = -self.kd * filtered_derivative # Negative because we differentiate measurement
        
        # Provisional Integral term
        provisional_i = self.integral + (self.ki * error * dt)
        
        # Compute total output
        output = p_out + provisional_i + d_out
        
        # Anti-windup and clamping
        if output > self.out_max:
            output = self.out_max
            # Only integrate if the integration direction is opposite to saturation
            if error < 0:
                self.integral = provisional_i
        elif output < self.out_min:
            output = self.out_min
            if error > 0:
                self.integral = provisional_i
        else:
            self.integral = provisional_i
            
        # Update state
        self.prev_measurement = measurement
        self.prev_derivative = filtered_derivative
        self.last_time = current_time
        
        return output

class RampGenerator:
    """
    Generates a moving setpoint for the PID controller to follow.
    """
    def __init__(self):
        self.t_start = None
        self.value_start = 0.0
        self.value_target = 0.0
        self.rate = 0.0 # units per second
        self.is_complete = False
        
    def start(self, value_start, value_target, rate):
        """
        Start the ramp.
        Args:
            value_start: Current actual value at start
            value_target: Target value
            rate: Absolute rate of change (e.g. mm/min or N/s). Must be positive.
        """
        self.t_start = time.perf_counter()
        self.value_start = value_start
        self.value_target = value_target
        self.rate = abs(rate)
        self.is_complete = False
        
    def tick(self):
        """
        Compute the setpoint for the current time.
        Returns:
            Current setpoint value
        """
        if self.t_start is None:
            return self.value_target
            
        current_time = time.perf_counter()
        elapsed = current_time - self.t_start
        
        # Determine direction
        if self.value_target > self.value_start:
            setpoint = self.value_start + (self.rate * elapsed)
            if setpoint >= self.value_target:
                setpoint = self.value_target
                self.is_complete = True
        else:
            setpoint = self.value_start - (self.rate * elapsed)
            if setpoint <= self.value_target:
                setpoint = self.value_target
                self.is_complete = True
                
        return setpoint
